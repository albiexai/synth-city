"""Dispatch routing + concurrency tests."""
import asyncio
import hashlib
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import datetime, timedelta
from io import StringIO

from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.config import settings
from app.database import Base
from app.models.database import (
    AgentTeamLaunch,
    AgentTeamLaunchItem,
    AgentTeamPreset,
    AgentTeamSlot,
    AgentPaneBinding,
    FactoryAuditEvent,
    GithubApprovalRequest,
    GithubAttemptScopeRevision,
    GithubWorkItem,
    GithubWorkspace,
    MailAgentSession,
    MailPaneLifecycle,
    MailMessage,
    MailReceipt,
    MailTeamMember,
    MailWakeAttempt,
    TeamGithubScope,
)
from app.models.schemas import MailMessageCreate
from app.services import decision_wait_service as decision_waits
from app.services import github_dispatch_service as dispatch_module
from app.services.agent_mail_service import MailDeliveryIntegrityError, agent_mail_service
from app.services.factory_audit_service import derive_actor
from app.services.github_dispatch_service import (
    AttemptState,
    GithubAuthModeUnresolved,
    GithubDispatchService,
    HandoffExternalEffectError,
    PartiallyPreparedAttempt,
    ResumeAttemptError,
    attempt_state,
    github_dispatch_service,
)
from app.services.github_workspace_service import (
    GithubWorkspaceConfigError,
    GithubWorkspaceCredentialRevokeError,
    github_workspace_service,
)
from app.services.github_app_auth_service import github_app_auth_service
from app.services.github_approval_service import github_approval_service
from app.utils.peer_process import read_proc_stat
from tests.agent_teams.ready_round import claim_start, dispatch_ready
from tests.agent_teams.test_github_verification_service import _database
from tests.test_host_time_away import asleep, start_without_database


async def _timer_clock(db):
    from app.services.instance_identity import install_factory_instance
    from tests.test_host_time_away import Host, run

    await install_factory_instance(await db.connection())
    await db.commit()
    host = Host()
    host.now = host.now._replace(wall=datetime.utcnow())  # the services compare with the real time
    controller = await run(async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False), host)
    return host, controller


async def _timer_after_host_gap(db, item, timer, should_stop=True, *authority):
    """Use a real gap and real timer, then let the existing test check its normal result."""
    if not should_stop:
        await timer()
        return
    from app.services import host_time_away as away
    from tests.test_host_time_away import advance_checks, HOUR

    host, controller = await _timer_clock(db)
    host.sleep(13 * HOUR)
    initial = item.dispatch_status, item.escalation_reason, tuple(row.status for row in authority)
    lease = await db.scalar(select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == item.id))
    await db.commit()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(away, "time_away", controller)
        for _ in range(2):
            await timer()  # before and after the clock reader records the gap
            for row in (item, *authority):
                await db.refresh(row)
            assert (item.dispatch_status, item.escalation_reason, tuple(row.status for row in authority)) == initial
            assert await db.scalar(select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == item.id)) == lease
            await db.commit()
            await controller.check()
        await advance_checks(controller, host, 900)
        await timer()


@pytest_asyncio.fixture
async def db():
    async with _database() as session:
        yield session


@pytest.fixture(autouse=True)
def host_has_enough_memory(monkeypatch):
    monkeypatch.setattr(
        github_dispatch_service,
        "_available_memory_mb",
        lambda: 999_999,
        raising=False,
    )

    async def reset_succeeds(*_args, **_kwargs):
        return None

    async def configure_succeeds(*_args, **_kwargs):
        return None

    async def config_runner_succeeds(_args):
        return 0, ""

    async def remote_succeeds(*_args, **_kwargs):
        return None

    monkeypatch.setattr(github_workspace_service, "reset_workspace", reset_succeeds)
    monkeypatch.setattr(
        github_workspace_service,
        "configure_dispatch_worktree",
        configure_succeeds,
    )
    monkeypatch.setattr(github_workspace_service, "_runner", config_runner_succeeds)
    monkeypatch.setattr(
        github_workspace_service,
        "validate_app_remote",
        remote_succeeds,
    )


@pytest.fixture(autouse=True)
def no_discovered_panes(monkeypatch):
    """Use synthetic pane identities when a dispatch case explicitly supplies them."""
    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        lambda: [],
    )
    monkeypatch.setattr(github_dispatch_service, "_resolve_pane_pid", lambda _target: None)


async def _team(db):
    preset = AgentTeamPreset(name="T", description="", created_by="t")
    db.add(preset)
    await db.flush()
    architect = AgentTeamSlot(
        preset_id=preset.id,
        position=0,
        display_name="Architect",
        provider="codex-cli",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        launch_mode="plain",
        launch_options={},
        enabled=True,
        area_labels=None,
        expertise="cross-cutting",
        role="Leader",
    )
    backend = AgentTeamSlot(
        preset_id=preset.id,
        position=1,
        display_name="Backend SME",
        provider="codex-cli",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        launch_mode="plain",
        launch_options={},
        enabled=True,
        area_labels=["area:backend"],
        expertise="backend",
    )
    db.add_all([architect, backend])
    await db.flush()
    preset.leader_slot_id = architect.id
    scope = TeamGithubScope(
        preset_id=preset.id,
        repo_owner="o",
        repo_name="r",
        repo_path="/tmp/r",
        base_ref="origin/master",
    )
    db.add(scope)
    await db.flush()
    db.add_all(
        [
            GithubWorkspace(scope_id=scope.id, path=f"/tmp/r-ws-{index}")
            for index in range(1, 6)
        ]
    )
    await db.commit()
    return preset, [architect, backend], scope


async def _lease_for(db, scope, item, **overrides):
    workspace = (
        await db.execute(
            select(GithubWorkspace)
            .where(
                GithubWorkspace.scope_id == scope.id,
                GithubWorkspace.leased_item_id.is_(None),
            )
            .limit(1)
        )
    ).scalar_one()
    workspace.leased_item_id = item.id
    workspace.leased_at = datetime.utcnow()
    workspace.lease_token = "t1"
    for key, value in overrides.items():
        setattr(workspace, key, value)
    await db.commit()
    return workspace


def _isolate_agent_mail_nudges(monkeypatch):
    async def keep_synthetic_sessions(_db):
        return None

    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", keep_synthetic_sessions)
    monkeypatch.setattr(
        agent_mail_service,
        "_send_tmux_inbox_check",
        lambda session, nudge_prompt="check inbox": {
            "target": session.tmux_target,
            "prompt": nudge_prompt,
        },
    )


async def _leased_item_for_reminder(
    db,
    scope,
    *,
    issue_number: int,
    dispatch_status: str,
    owner_slot_id: int | None = None,
    retry_requested_at: datetime | None = None,
    reminded_at: datetime | None = None,
):
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=issue_number,
        issue_title=f"Issue {issue_number}",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status=dispatch_status,
        owner_slot_id=owner_slot_id,
        retry_requested_at=retry_requested_at,
    )
    db.add(item)
    await db.flush()
    workspace = (
        await db.execute(
            select(GithubWorkspace)
            .where(
                GithubWorkspace.scope_id == scope.id,
                GithubWorkspace.leased_item_id.is_(None),
            )
            .order_by(GithubWorkspace.id)
        )
    ).scalars().first()
    workspace.leased_item_id = item.id
    workspace.lease_token = f"tok-{issue_number}"
    workspace.lease_release_reminded_at = reminded_at
    await db.commit()
    return item, workspace


class _LabelsClient:
    def __init__(self, labels):
        self._labels = labels

    async def list_repo_labels(self, owner, repo):
        return list(self._labels)


def _item(scope_id, number, labels):
    return (
        GithubWorkItem(
            scope_id=scope_id,
            issue_number=number,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="pending",
        ),
        [{"name": name} for name in labels],
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_auth_mode_normalizes_without_app_configuration():
    rows = (
        ('unknown', None, 'ambient', None),
        ('unknown', 42, 'ambient', None),
        ('ambient', None, 'ambient', None),
        ('ambient', 42, 'ambient', None),
    )
    for mode, installation_id, expected_mode, expected_id in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    _, _, scope = await _team(db)
                    scope.github_auth_mode = mode
                    scope.github_app_installation_id = installation_id
                    await db.commit()
                    monkeypatch.setattr(settings, "github_app_id", "")
                    monkeypatch.setattr(settings, "github_app_private_key_path", "")
                    monkeypatch.setattr(settings, "github_app_bot_login", "")

                    resolved = await github_dispatch_service._resolve_scope_auth_mode(db, scope)

                    await db.refresh(scope)
                    assert resolved == expected_mode
                    assert scope.github_auth_mode == expected_mode
                    assert scope.github_app_installation_id == expected_id
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {mode=}, {installation_id=}, {expected_mode=}, {expected_id=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stored_app_mode_does_not_re_resolve(db, monkeypatch):
    _, _, scope = await _team(db)
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 42
    await db.commit()
    calls = []

    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def unexpected_lookup(*_args):
        calls.append(True)
        return 99

    monkeypatch.setattr(
        github_app_auth_service,
        "resolve_installation",
        unexpected_lookup,
    )

    assert await github_dispatch_service._resolve_scope_auth_mode(db, scope) == "app"
    assert calls == []
    assert scope.github_app_installation_id == 42


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_incomplete_app_auth_refuses_dispatch_without_lookup():
    for check in (
        _exercise_app_without_installation_id_refuses_without_lookup,
        _exercise_partial_app_configuration_refuses_without_lookup,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await check(db, monkeypatch)


async def _exercise_app_without_installation_id_refuses_without_lookup(db, monkeypatch):
    _, _, scope = await _team(db)
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = None
    await db.commit()
    called = False

    async def unexpected_lookup(*_args):
        nonlocal called
        called = True
        return 99

    monkeypatch.setattr(
        github_app_auth_service,
        "resolve_installation",
        unexpected_lookup,
    )

    with pytest.raises(GithubAuthModeUnresolved):
        await github_dispatch_service._resolve_scope_auth_mode(db, scope)
    assert called is False


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("resolved_id", "expected"), [(55, "app"), (None, "ambient")])
async def test_unknown_mode_persists_lookup_answer(
    db, monkeypatch, resolved_id, expected
):
    _, _, scope = await _team(db)
    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key_path", "/tmp/app.pem")
    monkeypatch.setattr(settings, "github_app_bot_login", "deck[bot]")
    monkeypatch.setattr(
        github_app_auth_service,
        "require_configuration",
        lambda **_kwargs: None,
    )

    async def lookup(*_args):
        return resolved_id

    monkeypatch.setattr(github_app_auth_service, "resolve_installation", lookup)

    assert await github_dispatch_service._resolve_scope_auth_mode(db, scope) == expected
    await db.refresh(scope)
    assert scope.github_auth_mode == expected
    assert scope.github_app_installation_id == resolved_id


async def _exercise_partial_app_configuration_refuses_without_lookup(db, monkeypatch):
    _, _, scope = await _team(db)
    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key_path", "")
    monkeypatch.setattr(settings, "github_app_bot_login", "deck[bot]")
    called = False

    async def lookup(*_args):
        nonlocal called
        called = True
        return 55

    monkeypatch.setattr(github_app_auth_service, "resolve_installation", lookup)

    with pytest.raises(GithubAuthModeUnresolved):
        await github_dispatch_service._resolve_scope_auth_mode(db, scope)
    assert called is False
    assert scope.github_auth_mode == "unknown"


async def _create_registered_slot_member(db, slot: AgentTeamSlot) -> MailTeamMember:
    for index in range(2):
        db.add(
            MailTeamMember(
                identity_key=f"repo:offset:{slot.id}:{index}",
                repo_id="offset",
                repo_path="/tmp/offset",
                repo_name="offset",
                display_name=f"Offset {index}",
                participant_kind="repo",
            )
        )
    await db.flush()
    member = MailTeamMember(
        identity_key=f"slot:test:{slot.id}",
        repo_id=slot.repo_id,
        repo_path=slot.repo_path,
        repo_name=slot.repo_name,
        display_name=slot.display_name,
        participant_kind="team_slot",
        team_preset_id=slot.preset_id,
        team_slot_id=slot.id,
        role=slot.role,
        charter=slot.charter,
    )
    db.add(member)
    await db.commit()
    assert member.id != slot.id
    return member


async def _active_continuation(
    db,
    scope,
    owner_slot,
    *,
    issue_number,
    activated_at,
    owner_contact_at,
):
    owner_member = await _create_registered_slot_member(db, owner_slot)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=issue_number,
        issue_title="Continuation",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=owner_slot.id,
        dispatch_nonce=f"nonce-{issue_number}",
        dispatch_head_ref=f"deck/slot-{owner_slot.id}/issue-{issue_number}",
        dispatch_base_ref="origin/master",
        pr_number=issue_number,
        active_scope_revision=1,
        attempt_phase="implementation",
        continuation_activated_at=activated_at,
        first_brief_at=activated_at - timedelta(days=1),
        dispatched_at=activated_at - timedelta(days=1),
        updated_at=activated_at - timedelta(days=1),
    )
    db.add(item)
    await db.flush()
    workspace = await _lease_for(
        db,
        scope,
        item,
        lease_last_owner_contact_at=owner_contact_at,
    )
    revision = GithubAttemptScopeRevision(
        work_item_id=item.id,
        dispatch_nonce=item.dispatch_nonce,
        revision=1,
        owner_slot_id=owner_slot.id,
        owner_member_id=owner_member.id,
        phase="implementation",
        execution_target="workspace",
        summary="Continue one bounded fix",
        allowed_paths=["src/fix.py"],
        allowed_actions=["push_pr_head", "request_verification"],
        allowed_commands=["pytest -q"],
        prohibited_actions=[],
        tool_fallbacks={},
        baseline_head_sha="base-head",
        baseline_tree_sha="base-tree",
        originating_escalation_reason="retry_count_exhausted",
        expected_workspace_id=workspace.id,
        expected_lease_token_hash="hash",
        max_failed_heads=2,
        status="active",
    )
    db.add(revision)
    await db.commit()
    return item, workspace, revision, owner_member


async def _create_live_slot_launch_session(
    db,
    preset: AgentTeamPreset,
    slot: AgentTeamSlot,
    *,
    target: str,
) -> tuple[AgentTeamLaunch, MailAgentSession]:
    launch = AgentTeamLaunch(
        preset_id=preset.id,
        plan_hash=f"plan:{target}",
        status="running",
    )
    db.add(launch)
    await db.flush()
    db.add(
        AgentTeamLaunchItem(
            launch_id=launch.id,
            slot_id=slot.id,
            action="spawn",
            status="started",
            provider=slot.provider,
            repo_path=slot.repo_path,
            tmux_target=target,
        )
    )
    member = await agent_mail_service.get_or_create_slot_member(db, slot)
    session = MailAgentSession(
        member_id=member.id,
        provider=slot.provider,
        source="observed",
        session_key=f"tmux:{target}",
        cwd=slot.repo_path,
        tmux_target=target,
        team_preset_id=preset.id,
        team_slot_id=slot.id,
        mailbox_status="observed",
        last_seen_at=datetime.utcnow(),
    )
    db.add(session)
    await db.commit()
    return launch, session


async def _seed_observed_panes(db, preset, slot, panes):
    member = await _create_registered_slot_member(db, slot)
    for pane_id, target in panes:
        db.add(
            MailAgentSession(
                member_id=member.id,
                provider=slot.provider,
                source="observed",
                session_key=f"tmux:{pane_id}",
                pane_id=pane_id,
                cwd=slot.repo_path,
                tmux_target=target,
                team_preset_id=preset.id,
                team_slot_id=slot.id,
                mailbox_status="observed",
                last_seen_at=datetime.utcnow(),
            )
        )
    await db.commit()
    return member


def _pane(*, pane_id, target, cwd):
    return {
        "provider": "codex-cli",
        "provider_display_name": "Codex",
        "tmux_target": target,
        "session_name": target.split(":")[0],
        "window_name": "main",
        "pane_id": pane_id,
        "cwd": cwd,
        "pid": "4242",
        "status": "active",
    }


async def _launcher_that_must_not_run(*_args, **_kwargs):
    raise AssertionError("dispatch launched despite an ambiguous slot")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leader_bootstrap_includes_unblock_guidance():
    for check in (
        _exercise_bootstrap_prompt_appends_unblock_only_for_leader,
        _exercise_bootstrap_prompt_appends_unblock_even_with_custom_prompt,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_bootstrap_prompt_appends_unblock_only_for_leader(db):
    from app.services.agent_team_service import agent_team_service

    preset, slots, scope = await _team(db)
    leader, non_leader = slots[0], slots[1]

    leader_text = await agent_team_service._bootstrap_prompt(db, preset, leader)
    non_leader_text = await agent_team_service._bootstrap_prompt(db, preset, non_leader)

    guidance = github_dispatch_service._leader_unblock_instructions()
    assert guidance in leader_text
    assert "starts each item when its blockers are done" in guidance and "synth_city_list_work_items" in guidance
    assert "DEPENDENCIES:" not in non_leader_text


async def _exercise_bootstrap_prompt_appends_unblock_even_with_custom_prompt(db):
    from app.services.agent_team_service import agent_team_service

    preset, slots, scope = await _team(db)
    leader = slots[0]
    leader.bootstrap_prompt = "CUSTOM standing prompt."
    await db.commit()

    text = await agent_team_service._bootstrap_prompt(db, preset, leader)

    assert text.startswith("CUSTOM standing prompt.")
    assert "Do not keep a list" in text


@pytest.mark.asyncio
async def test_no_leader_text_asks_for_a_dependency_list():
    """The bootstrap text and every tool description. The merge notice has its own test."""
    from mcp_shim.agent_mail_server import mcp

    texts = {tool.name: tool.description for tool in await mcp.list_tools()}
    assert "synth_city_retry_work_item" in texts
    texts["bootstrap"] = github_dispatch_service._leader_unblock_instructions()
    for old in ("dependency map", "Blocked by #", "prerequisite #", "blockers are ALL", "dependency/milestone"):
        assert not [name for name, text in texts.items() if old.lower() in text.lower()], old


def test_review_loop_and_owner_followup_text_is_unchanged():
    """The text that #2708 had to leave as it was. Change the digest only together with that text."""
    _, mark, rest = github_dispatch_service._leader_unblock_instructions().partition("PR REVIEW LOOP (leader duty):")
    assert hashlib.sha256((mark + rest).encode()).hexdigest() == "e37b5b90d016742af91a5f1a047cebd76c0924601baba78eac326582e5eceea5"


@pytest.mark.asyncio
async def test_merge_notice_names_no_retry(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    from app.services.agent_mail_service import agent_mail_service

    leader_member = await agent_mail_service.get_or_create_slot_member(db, architect)
    await db.commit()
    merged = GithubWorkItem(
        scope_id=scope.id,
        issue_number=816,
        issue_title="baseline",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="merged",
    )
    dep1 = GithubWorkItem(
        scope_id=scope.id,
        issue_number=817,
        issue_title="build",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        status_note="Blocked by #816",
    )
    dep2 = GithubWorkItem(
        scope_id=scope.id,
        issue_number=818,
        issue_title="gmusic",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        status_note="Blocked by #817",
    )
    other = GithubWorkItem(
        scope_id=scope.id,
        issue_number=828,
        issue_title="docs",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
    )
    db.add_all([merged, dep1, dep2, other])
    await db.commit()

    await github_dispatch_service.notify_blocker_merged(db, scope, merged, slots)

    messages = (await db.execute(select(MailMessage))).scalars().all()
    hit = [
        message
        for message in messages
        if (message.payload or {}).get("kind") == "github_dispatch_blocker_merged"
    ]
    assert len(hit) == 1
    message = hit[0]
    assert message.recipient_member_id == leader_member.id
    assert "816" in (message.subject or "")
    assert message.payload["escalated_items"] == []
    assert message.body_markdown == ("Merged: issue #816. The factory starts what was waiting for it "
                                     "and names a stopped item that can be retried.")
    assert message.payload["issue_number"] == 816


@pytest.mark.asyncio
async def test_notify_blocker_merged_noop_when_no_leader_registered(db):
    preset, slots, scope = await _team(db)
    merged = GithubWorkItem(
        scope_id=scope.id,
        issue_number=816,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="merged",
    )
    db.add(merged)
    await db.commit()

    await github_dispatch_service.notify_blocker_merged(db, scope, merged, slots)

    messages = (await db.execute(select(MailMessage))).scalars().all()
    assert not [
        message
        for message in messages
        if (message.payload or {}).get("kind") == "github_dispatch_blocker_merged"
    ]


@pytest.mark.asyncio
async def test_work_item_has_lifecycle_columns(db):
    preset, slots, scope = await _team(db)
    now = datetime.utcnow()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=900,
        issue_title="x",
        issue_url="u",
        github_updated_at=now,
        dispatch_status="dispatched",
        dispatched_at=now,
        ack_received_at=now,
        last_nudge_at=now,
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    assert item.dispatched_at is not None
    assert item.ack_received_at is not None
    assert item.last_nudge_at is not None


def test_ack_lifecycle_settings_present():
    assert settings.github_leader_ack_timeout_seconds > 0
    assert settings.github_design_ack_multiplier >= 1
    assert settings.github_owner_idle_timeout_seconds > 0
    assert settings.github_nudge_grace_seconds > 0
    assert settings.github_continuation_proposal_expiry_seconds == 3600
    assert settings.github_continuation_leader_nudge_cooldown_seconds == 180
    assert settings.github_continuation_owner_ack_nudge_cooldown_seconds == 180
    assert settings.github_recovery_nudge_cooldown_seconds == 180


@pytest.mark.invariant
@pytest.mark.parametrize("rows", [
    pytest.param((
        ({'dispatch_nonce': None, 'dispatch_head_ref': None, 'approval_round_count': 0, 'owner_slot_id': 9, 'routing_method': 'old-route'}, AttemptState.UNPREPARED),
    ), id="unprepared"),
    pytest.param((
        ({'dispatch_nonce': '0123456789abcdef', 'dispatch_head_ref': 'deck/slot-9/issue-42-0123456789abcdef', 'dispatch_base_ref': 'origin/master', 'approval_round_count': 1, 'owner_slot_id': 9, 'routing_method': 'label'}, AttemptState.PREPARED),
    ), id="prepared"),
    pytest.param((
        ({'dispatch_nonce': None, 'dispatch_head_ref': 'head', 'approval_round_count': 1, 'owner_slot_id': 9, 'routing_method': 'label'}, PartiallyPreparedAttempt),
        ({'dispatch_nonce': '0123456789abcdef', 'dispatch_head_ref': None, 'approval_round_count': 1, 'owner_slot_id': 9, 'routing_method': 'label'}, PartiallyPreparedAttempt),
        ({'dispatch_nonce': '0123456789abcdef', 'dispatch_head_ref': 'head', 'approval_round_count': 0, 'owner_slot_id': 9, 'routing_method': 'label'}, PartiallyPreparedAttempt),
        ({'dispatch_nonce': '0123456789abcdef', 'dispatch_head_ref': 'head', 'approval_round_count': 1, 'owner_slot_id': None, 'routing_method': 'label'}, PartiallyPreparedAttempt),
        ({'dispatch_nonce': '0123456789abcdef', 'dispatch_head_ref': 'head', 'approval_round_count': 1, 'owner_slot_id': 9, 'routing_method': None}, PartiallyPreparedAttempt),
    ), id="partial-identity-rejected"),
])
def test_attempt_state_requires_one_complete_identity(rows):
    for values, expected in rows:
        try:
            _check_attempt_state_requires_one_complete_identity(values, expected)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {values=}, {expected=}")
            raise


def _check_attempt_state_requires_one_complete_identity(values, expected):
    item = GithubWorkItem(
        scope_id=1,
        issue_number=42,
        issue_title="attempt",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        **values,
    )

    if isinstance(expected, AttemptState):
        assert attempt_state(item) is expected
    else:
        original_nonce = item.dispatch_nonce
        with pytest.raises(expected):
            attempt_state(item)
        assert item.dispatch_nonce == original_nonce


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_prepare_attempt_commits_exact_identity_and_reuses_it(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=42,
        issue_title="attempt",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    calls = 0

    def fixed_nonce(size):
        nonlocal calls
        calls += 1
        assert size == 8
        return "0123456789abcdef"

    monkeypatch.setattr(
        "app.services.github_dispatch_service.secrets.token_hex", fixed_nonce
    )
    prepared = await github_dispatch_service.prepare_attempt(
        db,
        item,
        owner_slot_id=slots[1].id,
        routing_method="label",
        base_ref=scope.base_ref,
    )

    assert prepared.dispatch_head_ref == f"deck/slot-{slots[1].id}/issue-42-g1"
    assert calls == 1
    maker = async_sessionmaker(db.bind, expire_on_commit=False)
    async with maker() as second:
        persisted = await second.get(GithubWorkItem, item.id)
        assert persisted.owner_slot_id == slots[1].id
        assert persisted.routing_method == "label"
        assert persisted.dispatch_nonce == "0123456789abcdef"
        assert persisted.dispatch_attempt == 1
        assert persisted.dispatch_head_ref == prepared.dispatch_head_ref
        assert persisted.approval_round_count == 1

    reused = await github_dispatch_service.prepare_attempt(
        db,
        item,
        owner_slot_id=slots[0].id,
        routing_method="leader_fallback",
        base_ref="origin/other",
    )
    assert reused == prepared
    assert calls == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_prepare_attempt_advances_generation_across_retries_and_milestone_returns(db):
    _, slots, scope = await _team(db)
    issue = dict(scope_id=scope.id, issue_number=42, issue_title="Returning issue",
                 issue_url="u", github_updated_at=datetime.utcnow())
    item = GithubWorkItem(**issue)
    db.add(item)
    await db.commit()
    arguments = dict(owner_slot_id=slots[1].id, routing_method="label", base_ref=scope.base_ref)

    first = await github_dispatch_service.prepare_attempt(db, item, **arguments)
    await github_dispatch_service.reset_for_retry(db, item)
    assert item.dispatch_attempt == 1
    await db.commit()
    retry = await github_dispatch_service.prepare_attempt(db, item, **arguments)
    assert retry.dispatch_head_ref == f"deck/slot-{slots[1].id}/issue-42-g2"
    assert retry.dispatch_nonce != first.dispatch_nonce

    item.milestone_replaced_at = datetime.utcnow()
    item.dispatch_status = "cancelled"
    await db.flush()
    replacement = GithubWorkItem(**issue)
    db.add(replacement)
    await db.commit()

    returned = await github_dispatch_service.prepare_attempt(db, replacement, **arguments)
    assert returned.dispatch_head_ref == f"deck/slot-{slots[1].id}/issue-42-g3"
    assert replacement.dispatch_attempt == 3
    assert item.dispatch_attempt == 2 and item.dispatch_head_ref == retry.dispatch_head_ref


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_prepare_attempt_shares_generation_across_case_variant_repository_scopes(db):
    preset, slots, scope = await _team(db)
    other_scope = TeamGithubScope(
        preset_id=preset.id,
        repo_owner=scope.repo_owner.upper(),
        repo_name=scope.repo_name.upper(),
        repo_path=scope.repo_path,
        base_ref=scope.base_ref,
    )
    db.add(other_scope)
    await db.flush()
    issue = dict(issue_number=42, issue_title="Same repository issue",
                 issue_url="u", github_updated_at=datetime.utcnow())
    first_item = GithubWorkItem(scope_id=scope.id, **issue)
    second_item = GithubWorkItem(scope_id=other_scope.id, **issue)
    db.add_all([first_item, second_item])
    await db.commit()
    arguments = dict(owner_slot_id=slots[1].id, routing_method="label", base_ref=scope.base_ref)

    first = await github_dispatch_service.prepare_attempt(db, first_item, **arguments)
    second = await github_dispatch_service.prepare_attempt(db, second_item, **arguments)

    assert first.dispatch_head_ref == f"deck/slot-{slots[1].id}/issue-42-g1"
    assert second.dispatch_head_ref == f"deck/slot-{slots[1].id}/issue-42-g2"
    assert (first_item.dispatch_attempt, second_item.dispatch_attempt) == (1, 2)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_retry_reset_clears_previous_acknowledgement():
    for check in (
        _exercise_reset_for_retry_clears_ack_received_at,
        _exercise_reset_for_retry_without_a_lease_is_unchanged,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_reset_for_retry_clears_ack_received_at(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=819,
        issue_title="retry",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        issue_type="code",
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        ack_received_at=datetime(2026, 7, 24, 17, 30, 5),
        ack_approver_member_id=11,
        ack_evidence_message_id=12,
        ack_enforcement_epoch=1,
        ack_approval_round=2,
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref="deck/slot-1/issue-819-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=2,
        dispatched_at=datetime(2026, 7, 24, 17, 12, 0),
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.reset_for_retry(db, item)

    assert item.ack_received_at is None
    assert item.ack_approver_member_id is None
    assert item.ack_evidence_message_id is None
    assert item.ack_enforcement_epoch is None
    assert item.ack_approval_round is None
    assert item.dispatch_nonce is None
    assert item.dispatch_head_ref is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reset_for_retry_defers_while_a_lease_is_held(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=909,
        issue_title="retry",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref="deck/slot-1/issue-909-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=1,
    )
    db.add(item)
    await db.flush()
    workspace = (
        await db.execute(
            select(GithubWorkspace)
            .where(GithubWorkspace.scope_id == scope.id)
            .order_by(GithubWorkspace.id)
        )
    ).scalars().first()
    workspace.leased_item_id = item.id
    await db.commit()

    await github_dispatch_service.reset_for_retry(db, item)
    await db.commit()

    assert item.dispatch_status == "escalated"
    assert item.retry_requested_at is not None
    assert workspace.leased_item_id == item.id
    assert item.escalation_reason == "plan_blocked"
    assert item.dispatch_nonce == "0123456789abcdef"
    assert item.dispatch_head_ref == "deck/slot-1/issue-909-0123456789abcdef"


async def _exercise_reset_for_retry_without_a_lease_is_unchanged(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=910,
        issue_title="retry",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        ack_received_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.reset_for_retry(db, item)

    assert item.dispatch_status == "pending"
    assert item.retry_requested_at is None
    assert item.escalation_reason is None
    assert item.ack_received_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_promote_deferred_retry_after_release(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=911,
        issue_title="retry",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        retry_requested_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    promoted = await github_dispatch_service.promote_deferred_retries(db, scope)

    assert promoted == 1
    assert item.dispatch_status == "pending"
    assert item.retry_requested_at is None
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_promote_deferred_retry_waits_for_the_lease(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=912,
        issue_title="retry",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        retry_requested_at=datetime.utcnow(),
    )
    db.add(item)
    await db.flush()
    workspace = (
        await db.execute(
            select(GithubWorkspace)
            .where(GithubWorkspace.scope_id == scope.id)
            .order_by(GithubWorkspace.id)
        )
    ).scalars().first()
    workspace.leased_item_id = item.id
    await db.commit()

    assert await github_dispatch_service.promote_deferred_retries(db, scope) == 0
    assert item.dispatch_status == "escalated"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_dispatch_round_leaves_stopped_items_as_they_are(db):
    """#3193: the upgrade check lets these stay, so no round may start or change one, and each keeps its way back."""
    _, slots, scope = await _team(db)
    escalated, failed, waiting = [
        GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="t", issue_url="u",
                       github_updated_at=datetime.utcnow(), dispatch_status=status)
        for number, status in ((3191, "escalated"), (3192, "failed"), (3193, "pending"))
    ]
    db.add_all([escalated, failed, waiting])
    await db.commit()

    launcher = AsyncMock(return_value=SimpleNamespace(launch_id=1, items=[]))

    await dispatch_ready(db, scope, slots, launcher=launcher,
                         labels={number: ["area:backend"] for number in (3191, 3192, 3193)})

    for item in (escalated, failed, waiting):
        await db.refresh(item)
    assert (waiting.dispatch_status, launcher.await_count) == ("dispatched", 1)  # the round did start work
    assert [(item.dispatch_status, item.dispatch_nonce, item.retry_count) for item in (escalated, failed)] == [
        ("escalated", None, 0), ("failed", None, 0)]
    assert github_dispatch_service.retry_eligibility(escalated, pending_approval=False).allowed
    assert await github_dispatch_service.can_auto_retry_from_issue_update(db, failed)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_promote_deferred_retry_never_resets_released_pr_attempt(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=915,
        issue_title="preserved PR",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="retry_count_exhausted",
        retry_requested_at=datetime.utcnow(),
        pr_number=88,
        dispatch_nonce="preserved-nonce",
        retry_count=5,
        approval_round_count=2,
    )
    db.add(item)
    await db.commit()

    promoted = await github_dispatch_service.promote_deferred_retries(db, scope)

    assert promoted == 0
    assert item.dispatch_status == "escalated"
    assert item.retry_requested_at is not None
    assert item.pr_number == 88
    assert item.dispatch_nonce == "preserved-nonce"
    assert item.retry_count == 5
    assert item.approval_round_count == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_retry_does_not_overtake_release_end_to_end(db, monkeypatch):
    _, _, scope = await _team(db)
    resets: list[str] = []

    async def spy_reset(db_, scope_, workspace_):
        resets.append(workspace_.path)

    monkeypatch.setattr(github_workspace_service, "reset_workspace", spy_reset)

    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=913,
        issue_title="retry flow",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    workspace = await github_workspace_service.acquire(db, scope, item)
    first_token = workspace.lease_token
    assert first_token is not None
    assert resets == [workspace.path]

    item.dispatch_status = "escalated"
    item.escalation_reason = "plan_blocked"
    await db.commit()

    await github_dispatch_service.reset_for_retry(db, item)
    await db.commit()

    assert item.dispatch_status == "escalated"
    assert item.retry_requested_at is not None
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == first_token
    assert await github_dispatch_service.promote_deferred_retries(db, scope) == 0
    assert resets == [workspace.path]

    await github_workspace_service.release(db, item.id)
    assert await github_dispatch_service.promote_deferred_retries(db, scope) == 1
    assert item.dispatch_status == "pending"
    assert item.retry_requested_at is None

    reacquired = await github_workspace_service.acquire(db, scope, item)
    assert reacquired.lease_token != first_token
    assert len(resets) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_deferred_retry_preserves_escalation_context_on_reescalation(db):
    _, _, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=914,
        issue_title="retry context",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="plan_blocked",
        status_note="original context",
    )
    db.add(item)
    await db.flush()
    workspace = (
        await db.execute(
            select(GithubWorkspace)
            .where(GithubWorkspace.scope_id == scope.id)
            .order_by(GithubWorkspace.id)
        )
    ).scalars().first()
    workspace.leased_item_id = item.id
    await db.commit()

    await github_dispatch_service.reset_for_retry(db, item)
    deferred_note = item.status_note
    changed = github_dispatch_service._apply_escalation(
        item, "owner_offline", "replacement note"
    )

    assert item.escalation_reason == "plan_blocked"
    assert changed is False
    assert item.status_note == deferred_note


@pytest.mark.invariant
def test_ack_not_satisfied_by_ack_older_than_current_dispatch():
    item = GithubWorkItem(
        scope_id=1,
        issue_number=819,
        issue_type="code",
        dispatch_status="dispatched",
        ack_received_at=datetime(2026, 7, 24, 17, 30, 5),
        dispatched_at=datetime(2026, 7, 24, 18, 35, 56),
    )

    assert github_dispatch_service._ack_satisfied(item) is False


@pytest.mark.invariant
def test_ack_satisfied_when_ack_follows_dispatch():
    item = GithubWorkItem(
        scope_id=1,
        issue_number=819,
        issue_type="code",
        dispatch_status="dispatched",
        dispatched_at=datetime(2026, 7, 24, 18, 35, 56),
        ack_received_at=datetime(2026, 7, 24, 18, 40, 0),
    )

    assert github_dispatch_service._ack_satisfied(item) is True


@pytest.mark.invariant
def test_pr_number_satisfies_ack_regardless_of_stale_ack():
    item = GithubWorkItem(
        scope_id=1,
        issue_number=819,
        issue_type="code",
        dispatch_status="dispatched",
        pr_number=865,
        ack_received_at=datetime(2026, 7, 24, 17, 30, 5),
        dispatched_at=datetime(2026, 7, 24, 18, 35, 56),
    )

    assert github_dispatch_service._ack_satisfied(item) is True


@pytest.mark.asyncio
async def test_dispatch_pending_stamps_dispatched_at(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=910,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _Result:
        launch_id = 910
        items = []

    async def fake_launcher(db_, preset_id, request):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={910: [scope.dispatch_label, "area:backend"]},
        details={910: {"body": "do the thing"}},
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.dispatched_at is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_label_removal_preserves_and_warns_about_started_attempt(db):
    _, slots, scope = await _team(db)
    owner = slots[1]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=912,
        issue_title="started stale item",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.flush()
    workspace = await github_workspace_service.acquire(db, scope, item)
    await github_dispatch_service.prepare_attempt(
        db,
        item,
        owner_slot_id=owner.id,
        routing_method="label",
        base_ref="origin/master",
    )

    async def unexpected_launcher(*_args, **_kwargs):
        raise AssertionError("a started item without the dispatch label must not launch")

    item.first_brief_at = datetime.utcnow()
    await dispatch_ready(
        db, scope, slots, launcher=unexpected_launcher, details={912: {"labels": [{"name": "area:backend"}]}})

    await db.refresh(item)
    await db.refresh(workspace)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "dispatch_label_removed"
    assert "pane may still be live" in item.status_note
    assert "Do NOT retry or release" in item.status_note
    assert workspace.leased_item_id == item.id


@pytest.mark.asyncio
async def test_ack_prompt_has_no_owner_side_timeout(db):
    preset, slots, scope = await _team(db)
    architect = next(slot for slot in slots if slot.display_name == "Architect")
    leader_member = await _create_registered_slot_member(db, architect)
    instruction = github_dispatch_service._leader_ack_instruction(
        architect, leader_member, before="editing files"
    )
    assert "ack_received" in instruction
    assert "minute" not in instruction.lower()
    assert "give up" not in instruction.lower()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_report_ack_received_records_approved_leader_evidence(
    db, monkeypatch
):
    preset, slots, scope = await _team(db)
    leader_member = await _create_registered_slot_member(db, slots[0])
    owner_member = await _create_registered_slot_member(db, slots[1])
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=911,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
        dispatched_at=datetime.utcnow(),
        last_nudge_at=datetime.utcnow(),
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{slots[1].id}/issue-911-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=1,
    )
    db.add(item)
    await db.flush()
    root = MailMessage(
        kind="context_request",
        sender_member_id=owner_member.id,
        recipient_member_id=leader_member.id,
        body_markdown="plan",
        payload={
            "work_item_id": item.id,
            "dispatch_nonce": item.dispatch_nonce,
            "approval_round": 1,
        },
        approval_round=1,
        request_status="answered",
    )
    db.add(root)
    await db.flush()
    approval = GithubApprovalRequest(
        work_item_id=item.id,
        request_kind="initial_plan",
        dispatch_nonce=item.dispatch_nonce,
        approval_round=1,
        owner_member_id=owner_member.id,
        leader_member_id=leader_member.id,
        request_message_id=root.id,
        request_fingerprint="approved-plan",
        status="approved",
        reason="approved",
        decided_at=datetime.utcnow(),
    )
    db.add(approval)
    await db.flush()
    answer = MailMessage(
        kind="answer",
        thread_root_id=root.id,
        sender_member_id=leader_member.id,
        body_markdown="approved",
        payload={"approval_request_id": approval.id},
        approval_round=1,
        decision="approved",
        delivery_key=f"github-approval:{approval.id}:decision",
        created_at=datetime.utcnow(),
    )
    later_answer = MailMessage(
        kind="answer",
        thread_root_id=root.id,
        sender_member_id=leader_member.id,
        body_markdown="approved again",
        approval_round=1,
        decision="approved",
        created_at=datetime.utcnow() + timedelta(seconds=1),
    )
    db.add_all([answer, later_answer])
    await db.flush()
    approval.decision_message_id = answer.id
    await db.commit()

    evidence = await github_dispatch_service.record_ack_received(db, item, scope)

    await db.refresh(item)
    assert evidence.ok is True
    assert item.ack_received_at is not None
    assert item.ack_approver_member_id == leader_member.id
    assert item.ack_evidence_message_id == answer.id
    assert item.ack_enforcement_epoch == 1
    assert item.ack_approval_round == 1
    assert item.last_nudge_at is None
    assert item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((('self_ack', 'self_ack'),), id="self-ack"),
    pytest.param((
        ('non_leader', 'not_designated_approver'),
        ('slotless', 'not_designated_approver'),
    ), id="not-designated-approver"),
    pytest.param((
        ('no_linkage', 'no_linkage'),
        ('missing_round', 'no_linkage'),
    ), id="no-linkage"),
    pytest.param((
        ('stale_nonce', 'stale_nonce'),
        ('null_item_nonce', 'stale_nonce'),
    ), id="stale-nonce"),
    pytest.param((('stale_round', 'stale_round'),), id="stale-round"),
    pytest.param((('no_leader', 'no_leader'),), id="no-leader"),
    pytest.param((('no_owner', 'no_owner'),), id="no-owner"),
    pytest.param((('rejected', 'rejected'),), id="rejected"),
    pytest.param((
        ('no_decision', 'no_decision'),
        ('wrong_delivery_key', 'no_decision'),
    ), id="no-decision"),
])
async def test_ack_evidence_refusal_matrix(rows):
    for case, expected_reason in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_ack_evidence_refusal_matrix(db, monkeypatch, case, expected_reason)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}, {expected_reason=}")
            raise


async def _check_ack_evidence_refusal_matrix(db, monkeypatch, case, expected_reason):
    _preset, slots, scope = await _team(db)
    leader_member = (
        None
        if case == "no_leader"
        else await _create_registered_slot_member(db, slots[0])
    )
    if case == "self_ack":
        owner_slot = slots[0]
        owner_member = leader_member
    else:
        owner_slot = slots[1]
        owner_member = (
            None
            if case == "no_owner"
            else await _create_registered_slot_member(db, owner_slot)
        )
    if case == "no_leader":
        _preset.leader_slot_id = None
    item_round = 2 if case == "stale_round" else 1
    item_nonce = None if case == "null_item_nonce" else "0123456789abcdef"
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=912,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=owner_slot.id,
        dispatched_at=datetime.utcnow(),
        dispatch_nonce=item_nonce,
        dispatch_head_ref=f"deck/slot-{owner_slot.id}/issue-912-head",
        dispatch_base_ref="origin/master",
        approval_round_count=item_round,
    )
    db.add(item)
    await db.flush()

    root = None
    approval = None
    if case not in {"self_ack", "no_linkage", "no_leader", "no_owner"}:
        payload = {
            "work_item_id": item.id,
            "dispatch_nonce": item_nonce,
            "approval_round": item_round,
        }
        if case == "missing_round":
            payload.pop("approval_round")
        elif case == "stale_nonce":
            payload["dispatch_nonce"] = "previous-attempt"
        elif case == "null_item_nonce":
            payload["dispatch_nonce"] = None
        elif case == "stale_round":
            payload["approval_round"] = 1
        root = MailMessage(
            kind="context_request",
            sender_member_id=owner_member.id,
            recipient_member_id=leader_member.id,
            body_markdown="plan",
            payload=payload,
            approval_round=payload.get("approval_round"),
            request_status="answered",
        )
        db.add(root)
        await db.flush()

    answer = None
    if case in {
        "non_leader",
        "slotless",
        "rejected",
        "no_decision",
        "wrong_delivery_key",
    }:
        sender = leader_member
        decision = "approved"
        if case == "non_leader":
            sender = owner_member
        elif case == "slotless":
            sender = MailTeamMember(
                identity_key="repo:slotless-reviewer",
                repo_id="r",
                repo_path="/tmp/r",
                repo_name="r",
                display_name="Slotless",
                participant_kind="repo",
            )
            db.add(sender)
            await db.flush()
        elif case == "rejected":
            decision = "rejected"
        elif case == "no_decision":
            decision = None
        if decision is not None:
            answer = MailMessage(
                kind="answer",
                thread_root_id=root.id,
                sender_member_id=sender.id,
                body_markdown="review",
                approval_round=item_round,
                decision=decision,
            )
            db.add(answer)
            await db.flush()
    if case not in {
        "self_ack",
        "no_linkage",
        "missing_round",
        "no_leader",
        "no_owner",
    }:
        request_nonce = (
            "previous-attempt"
            if case in {"stale_nonce", "null_item_nonce"}
            else item_nonce
        )
        request_round = 1 if case == "stale_round" else item_round
        request_status = (
            "rejected"
            if case == "rejected"
            else "approved"
            if case in {"non_leader", "slotless", "wrong_delivery_key"}
            else "pending"
        )
        approval = GithubApprovalRequest(
            work_item_id=item.id,
            request_kind="initial_plan",
            dispatch_nonce=request_nonce,
            approval_round=request_round,
            owner_member_id=owner_member.id,
            leader_member_id=leader_member.id,
            request_message_id=root.id,
            decision_message_id=answer.id if answer is not None else None,
            request_fingerprint=f"case:{case}",
            status=request_status,
            reason="review" if request_status != "pending" else None,
            decided_at=(
                datetime.utcnow() if request_status != "pending" else None
            ),
        )
        db.add(approval)
    await db.commit()

    evidence = await github_dispatch_service.record_ack_received(db, item, scope)

    assert evidence.ok is False
    assert evidence.reason == expected_reason
    stored = (
        await db.execute(
            text(
                "SELECT ack_received_at, ack_approver_member_id, "
                "ack_evidence_message_id, ack_enforcement_epoch, "
                "ack_approval_round FROM github_work_items WHERE id = :id"
            ),
            {"id": item.id},
        )
    ).one()
    assert tuple(stored) == (None, None, None, None, None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_member_resolution_uses_id_as_timestamp_tiebreak(db):
    preset, slots, _scope = await _team(db)
    tied_at = datetime.utcnow()
    older = MailTeamMember(
        identity_key="slot:tied:older",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Older",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
        updated_at=tied_at,
    )
    current = MailTeamMember(
        identity_key="slot:tied:current",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Current",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
        updated_at=tied_at,
    )
    db.add_all([older, current])
    await db.commit()

    resolved = await github_dispatch_service._slot_member(db, slots[1].id)

    assert current.id > older.id
    assert resolved.id == current.id


@pytest.mark.asyncio
async def test_route_by_label_match(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=1,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()
    owner_id, method = await github_dispatch_service.route_item(
        db,
        item,
        slots,
        issue_labels=["area:backend"],
    )
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    assert owner_id == backend.id
    assert method == "label"


@pytest.mark.asyncio
async def test_route_classification_fallback(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=2,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")

    async def fake_classify(it, candidate_slots):
        return backend.id

    owner_id, method = await github_dispatch_service.route_item(
        db,
        item,
        slots,
        issue_labels=["no-area-label"],
        classify=fake_classify,
    )
    assert owner_id == backend.id
    assert method == "classified"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_routing_excludes_the_leader():
    for check in (
        _exercise_route_never_falls_back_to_the_leader,
        _exercise_route_skips_a_leader_that_carries_the_matching_area_label,
        _exercise_a_team_with_only_a_leader_keeps_every_item_pending,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_route_never_falls_back_to_the_leader(db):
    preset, slots, scope = await _team(db)
    for slot in slots:
        slot.expertise = None
    await db.commit()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=3,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()
    owner_id, method = await github_dispatch_service.route_item(
        db, item, slots, ["nothing"], leader_slot_id=preset.leader_slot_id
    )
    assert (owner_id, method) == (None, "no_eligible_owner")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_busy_when_dispatched_item_exists(db):
    preset, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    db.add(
        GithubWorkItem(
            scope_id=scope.id,
            issue_number=10,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="dispatched",
            owner_slot_id=backend.id,
        )
    )
    await db.commit()
    assert await github_dispatch_service.slot_is_busy(db, backend.id) is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_free_when_only_awaiting_human_review(db):
    preset, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    db.add(
        GithubWorkItem(
            scope_id=scope.id,
            issue_number=11,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="awaiting_human_review",
            owner_slot_id=backend.id,
        )
    )
    await db.commit()
    assert await github_dispatch_service.slot_is_busy(db, backend.id) is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_slot_busy_during_pending_handoff_on_both_sides(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    db.add(
        GithubWorkItem(
            scope_id=scope.id,
            issue_number=12,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="dispatched",
            owner_slot_id=architect.id,
            handoff_state="pending",
            handoff_target_slot_id=backend.id,
        )
    )
    await db.commit()
    assert await github_dispatch_service.slot_is_busy(db, architect.id) is True
    assert await github_dispatch_service.slot_is_busy(db, backend.id) is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_launches_and_marks_dispatched(db):
    preset, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=20,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    launched = {}

    class _Result:
        launch_id = 99

    async def fake_launcher(db_, preset_id, request):
        launched["preset_id"] = preset_id
        launched["override"] = request.repo_path_override
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        client=_LabelsClient(["area:backend"]),
        classify=None,
        launcher=fake_launcher,
        labels={20: ["area:backend"]},
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.owner_slot_id == backend.id
    assert item.routing_method == "label"
    assert item.launch_id == 99
    assert item.pending_reason is None
    assert launched["override"] == "/tmp/r-ws-1"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_records_complete_pane_identity():
    for check in (
        _exercise_dispatch_captures_pane_pid_from_launch_result,
        _exercise_dispatch_resolves_pane_pid_from_tmux_target,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await check(db, monkeypatch)


async def _exercise_dispatch_captures_pane_pid_from_launch_result(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=201,
        issue_title="Capture pid",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = "pending_registration"
        tmux_target = "deck:1.0"
        pane_pid = 4242

    class _Result:
        launch_id = 201
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    monkeypatch.setattr(github_workspace_service, "_read_proc_start", lambda _pid: "9001")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={201: ["area:backend"]},
    )

    workspace = (
        await db.execute(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))
    ).scalar_one()
    assert item.dispatch_status == "dispatched"
    assert workspace.leased_owner_pid == 4242
    assert workspace.leased_owner_proc_start == "9001"


async def _exercise_dispatch_resolves_pane_pid_from_tmux_target(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=202,
        issue_title="Resolve pid",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = "pending_registration"
        tmux_target = "deck:2.0"
        pane_pid = None

    class _Result:
        launch_id = 202
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    monkeypatch.setattr(github_dispatch_service, "_resolve_pane_pid", lambda _target: 5252)
    monkeypatch.setattr(github_workspace_service, "_read_proc_start", lambda _pid: "9002")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={202: ["area:backend"]},
    )

    workspace = (
        await db.execute(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))
    ).scalar_one()
    assert workspace.leased_owner_pid == 5252
    assert workspace.leased_owner_proc_start == "9002"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_leaves_incomplete_pane_identity_empty():
    for check in (
        _exercise_dispatch_without_resolvable_pane_pid_still_dispatches,
        _exercise_dispatch_keeps_pid_pair_null_when_proc_start_is_unreadable,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await check(db, monkeypatch)


async def _exercise_dispatch_without_resolvable_pane_pid_still_dispatches(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=203,
        issue_title="Missing pid",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = "pending_registration"
        tmux_target = "deck:3.0"
        pane_pid = None

    class _Result:
        launch_id = 203
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    monkeypatch.setattr(github_dispatch_service, "_resolve_pane_pid", lambda _target: None)

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={203: ["area:backend"]},
    )

    workspace = (
        await db.execute(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))
    ).scalar_one()
    assert item.dispatch_status == "dispatched"
    assert workspace.leased_owner_pid is None
    assert workspace.leased_owner_proc_start is None


async def _exercise_dispatch_keeps_pid_pair_null_when_proc_start_is_unreadable(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=204,
        issue_title="Unreadable pid",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = "pending_registration"
        tmux_target = "deck:4.0"
        pane_pid = 6262

    class _Result:
        launch_id = 204
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    def unreadable(_pid):
        raise PermissionError("denied")

    monkeypatch.setattr(github_workspace_service, "_read_proc_start", unreadable)

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={204: ["area:backend"]},
    )

    workspace = (
        await db.execute(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))
    ).scalar_one()
    assert item.dispatch_status == "dispatched"
    assert workspace.leased_owner_pid is None
    assert workspace.leased_owner_proc_start is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_passes_issue_specific_owner_brief():
    with_predecessor_rows = (False, True)
    for with_predecessor in with_predecessor_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_dispatch_pending_passes_issue_specific_owner_brief(db, monkeypatch, with_predecessor)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {with_predecessor=}")
            raise


async def _check_dispatch_pending_passes_issue_specific_owner_brief(db, monkeypatch, with_predecessor):
    from app.services.github_watcher_service import defer_milestone_exit

    _isolate_agent_mail_nudges(monkeypatch)
    nudge_prompts = []

    async def capture_nudge_prompt(_db, _member_ids, **kwargs):
        nudge_prompts.append(kwargs.get("nudge_prompt"))
        return []

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", capture_nudge_prompt)
    preset, slots, scope = await _team(db)
    architect = next(slot for slot in slots if slot.display_name == "Architect")
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    leader_member = await _create_registered_slot_member(db, architect)
    if with_predecessor:
        previous_preset = AgentTeamPreset(name="Former team", backlog_milestone="V1")
        db.add(previous_preset)
        await db.flush()
        previous_scope = TeamGithubScope(preset_id=previous_preset.id, repo_owner=scope.repo_owner,
                                         repo_name=scope.repo_name, repo_path=scope.repo_path)
        db.add(previous_scope)
        await db.flush()
        previous = GithubWorkItem(
            scope_id=previous_scope.id, issue_number=833, issue_title="Add agent docs",
            issue_url="https://github.com/o/r/issues/833", github_updated_at=datetime.utcnow(),
            dispatch_status="pending", dispatch_head_ref="previous/issue-833",
        )
        db.add(previous)
        await db.commit()
        await defer_milestone_exit(db, previous_scope, previous, "V2")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=833,
        issue_title="Add agent docs",
        issue_url="https://github.com/o/r/issues/833",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        brief_delivery_nudge_at=datetime.utcnow(),
        brief_delivery_nudge_count=2,
    )
    db.add(item)
    await db.commit()

    launched = {}

    class _Result:
        launch_id = 833

    async def fake_launcher(db_, preset_id, request):
        launched["request"] = request
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={833: [scope.dispatch_label, "area:backend"]},
        details={
            833: {
                "body": "Acceptance criteria and verification steps.",
                "labels": [
                    {"name": "area:backend"},
                    {"name": scope.dispatch_label},
                ],
            }
        },
    )

    prompt = launched["request"].slot_prompt_overrides[backend.id]
    assert "Issue: #833 — Add agent docs" in prompt
    assert "https://github.com/o/r/issues/833" in prompt
    assert "Acceptance criteria and verification steps." in prompt
    assert "synth_city_report_dispatch_status" in prompt
    assert "synth_city_request_work_item_approval" in prompt
    assert f"Agent Mail member_id={leader_member.id}" in prompt
    assert f"work_item_id={item.id}" in prompt
    assert f"slot_id={architect.id}" not in prompt
    assert f"to_member_id={architect.id}" not in prompt
    assert "wait for the explicit decision before starting implementation" in prompt
    assert "A prose reply is not approval" in prompt
    assert "synth_city_approve_work_item" in prompt
    assert "open a draft PR" in prompt
    assert "Workspace: /tmp/r-ws-1" in prompt
    assert "leased exclusively" in prompt
    assert "Do NOT create, move or remove git worktrees" in prompt
    if with_predecessor:
        assert f"Previous milestone work item {previous.id}" in prompt
        assert "previous/issue-833" in prompt

    member = (
        await db.execute(select(MailTeamMember).where(MailTeamMember.team_slot_id == backend.id))
    ).scalar_one()
    message = (
        await db.execute(
            select(MailMessage).where(MailMessage.recipient_member_id == member.id)
        )
    ).scalar_one()
    assert message.subject == "Autonomous dispatch: issue #833"
    assert "Issue: #833 — Add agent docs" in message.body_markdown
    assert "Acceptance criteria and verification steps." in message.body_markdown
    assert f"Agent Mail member_id={leader_member.id}" in message.body_markdown
    if with_predecessor:
        assert f"Previous milestone work item {previous.id}" in message.body_markdown
        assert "previous/issue-833" in message.body_markdown
    assert f"work_item_id={item.id}" in message.body_markdown
    assert f"slot_id={architect.id}" not in message.body_markdown
    assert "wait for the explicit decision before starting implementation" in message.body_markdown
    assert item.brief_message_id == message.id
    assert item.brief_delivery_nudge_at is None
    assert item.brief_delivery_nudge_count is None
    assert len(nudge_prompts) == 1
    assert f"work item {item.id}" in nudge_prompts[0]
    assert "issue #833" in nudge_prompts[0]
    assert "execute that assignment now" in nudge_prompts[0]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_every_report_instruction_carries_the_lease_token(db):
    _, slots, scope = await _team(db)
    workspace = (
        await db.execute(select(GithubWorkspace).order_by(GithubWorkspace.id))
    ).scalars().first()
    workspace.lease_token = "tok-brief"
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=94,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
    )
    db.add(item)
    await db.commit()

    brief = github_dispatch_service._dispatch_brief(
        item,
        scope,
        workspace,
        owner_slot_id=slots[1].id,
        preset_slots=slots,
    )

    call_lines = [
        line
        for line in brief.splitlines()
        if "synth_city_report_dispatch_status(work_item_id=" in line
    ]
    assert len(call_lines) >= 4
    for line in call_lines:
        assert 'lease_token="tok-brief"' in line, f"missing token: {line}"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((('ambient', 'auto', 'code', True),), id="closing-reference"),
    pytest.param((
        ('ambient', 'human', 'code', False),
        ('ambient', 'auto', 'design', False),
        ('app', 'auto', 'code', False),
    ), id="no-closing-reference"),
])
async def test_only_ambient_auto_code_brief_asks_for_a_closing_reference(rows):
    for auth_mode, policy, issue_type, expects_reference in rows:
        try:
            async with _database() as db:
                _, slots, scope = await _team(db)
                scope.github_auth_mode = auth_mode
                scope.merge_policy = policy
                workspace = (await db.execute(select(GithubWorkspace).order_by(GithubWorkspace.id))).scalars().first()
                item = GithubWorkItem(scope_id=scope.id, issue_number=94, issue_title="x", issue_url="u",
                    issue_type=issue_type, github_updated_at=datetime.utcnow(), dispatch_status="dispatched",
                    dispatch_head_ref="fixture-branch")
                db.add(item)
                await db.commit()

                brief = github_dispatch_service._dispatch_brief(
                    item, scope, workspace, owner_slot_id=slots[1].id, preset_slots=slots)
                assert ("`Closes #94`" in brief) is expects_reference
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {auth_mode=}, {policy=}, {issue_type=}, {expects_reference=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_app_brief_uses_persisted_head_and_deck_owned_pr_contract(db):
    _, slots, scope = await _team(db)
    scope.github_auth_mode = "app"
    workspace = (
        await db.execute(select(GithubWorkspace).order_by(GithubWorkspace.id))
    ).scalars().first()
    workspace.lease_token = "tok-app-brief"
    owner = slots[1]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=95,
        issue_title="App PR",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=owner.id,
        dispatch_head_ref=f"deck/slot-{owner.id}/issue-95-persisted",
        dispatch_base_ref="origin/master",
    )
    db.add(item)
    await db.commit()
    scope.base_ref = "origin/release"
    await db.commit()

    brief = github_dispatch_service._dispatch_brief(
        item,
        scope,
        workspace,
        owner_slot_id=owner.id,
        preset_slots=slots,
    )

    assert item.dispatch_head_ref in brief
    assert "detached HEAD at origin/master" in brief
    assert "detached HEAD at origin/release" not in brief
    assert f"Synth-City-Agent-Slot: {owner.id} ({owner.display_name})" in brief
    assert f"Synth-City-Work-Item: {item.id}" in brief
    assert f"git push -u origin {item.dispatch_head_ref}" in brief
    assert f'head_ref="{item.dispatch_head_ref}"' in brief
    assert 'status="pr_ready"' in brief
    assert "pr_opened" not in brief
    assert "Albiex Synth City creates the initial PR title and body" in brief


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_design_dispatch_brief_uses_design_pipeline_language(db):
    preset, slots, scope = await _team(db)
    architect = next(slot for slot in slots if slot.display_name == "Architect")
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    leader_member = await _create_registered_slot_member(db, architect)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=835,
        issue_title="Write design note",
        issue_url="https://github.com/o/r/issues/835",
        github_updated_at=datetime.utcnow(),
        issue_type="design",
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    launched = {}

    class _Result:
        launch_id = 835

    async def fake_launcher(db_, preset_id, request):
        launched["request"] = request
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={835: [scope.design_label, "area:backend"]},
        details={835: {"body": "Capture design rationale."}},
    )

    prompt = launched["request"].slot_prompt_overrides[backend.id]
    assert "Pipeline: design" in prompt
    assert "do not rely on CI or auto-merge" in prompt
    assert "human-reviewed PR" in prompt
    assert f"Agent Mail member_id={leader_member.id}" in prompt
    assert f"work_item_id={item.id}" in prompt
    assert f"slot_id={architect.id}" not in prompt


@pytest.mark.asyncio
async def test_dispatch_brief_uses_discovery_when_leader_member_missing(db):
    preset, slots, scope = await _team(db)
    architect = next(slot for slot in slots if slot.display_name == "Architect")
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=837,
        issue_title="Small docs follow-up",
        issue_url="https://github.com/o/r/issues/837",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    launched = {}

    class _Result:
        launch_id = 837

    async def fake_launcher(db_, preset_id, request):
        launched["request"] = request
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={837: [scope.dispatch_label, "area:backend"]},
        details={837: {"body": "Tiny docs follow-up."}},
    )

    prompt = launched["request"].slot_prompt_overrides[backend.id]
    assert "Team leader / approver: Architect" in prompt
    assert "Leader Agent Mail member is not registered yet" in prompt
    assert "derives the current designated Leader server-side" in prompt
    assert "do not guess or supply a member id" in prompt
    assert f"slot_id={architect.id}" not in prompt
    assert f"to_member_id={architect.id}" not in prompt


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_reuses_and_still_passes_the_repo_override(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=23,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    launched = {}

    class _Result:
        launch_id = 100

    async def fake_launcher(db_, preset_id, request):
        launched["reuse_existing"] = request.reuse_existing
        launched["override"] = request.repo_path_override
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        client=_LabelsClient(["area:backend"]),
        launcher=fake_launcher,
        labels={23: ["area:backend"]},
    )

    assert launched["reuse_existing"] is True
    assert launched["override"] == "/tmp/r-ws-1"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_queues_same_batch_items_for_same_slot(db):
    preset, slots, scope = await _team(db)
    first = GithubWorkItem(
        scope_id=scope.id,
        issue_number=24,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    second = GithubWorkItem(
        scope_id=scope.id,
        issue_number=25,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add_all([first, second])
    await db.commit()
    launches = []

    class _Result:
        launch_id = 101

    async def fake_launcher(db_, preset_id, request):
        launches.append(request.slot_ids[0])
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        client=_LabelsClient(["area:backend"]),
        launcher=fake_launcher,
        labels={24: ["area:backend"], 25: ["area:backend"]},
    )
    await db.refresh(first)
    await db.refresh(second)
    assert len(launches) == 1
    assert first.dispatch_status == "dispatched"
    assert second.dispatch_status == "pending"
    assert second.pending_reason == "queued_slot_busy"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_commits_success_before_later_plan_block(db):
    preset, slots, scope = await _team(db)
    first = GithubWorkItem(
        scope_id=scope.id,
        issue_number=26,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    second = GithubWorkItem(
        scope_id=scope.id,
        issue_number=27,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add_all([first, second])
    await db.commit()
    calls = 0

    class _Result:
        launch_id = 102

    async def fake_launcher(db_, preset_id, request):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("plan is blocked")
        return _Result()

    docs = await _slot(db, preset, 2, "Docs", area_labels=["area:docs"])
    await dispatch_ready(
        db,
        scope,
        [*slots, docs],
        client=_LabelsClient(["area:backend", "area:docs"]),
        launcher=fake_launcher,
        labels={26: ["area:docs"], 27: ["area:backend"]},
    )
    await db.refresh(first)
    await db.refresh(second)
    assert first.dispatch_status == "dispatched"
    assert second.dispatch_status == "escalated"
    assert second.escalation_reason == "plan_blocked"


@pytest.mark.asyncio
async def test_escalate_sets_reason_for_active_item(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=62,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.escalate(db, item, "plan_blocked", "needs a human plan")

    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "plan_blocked"
    assert item.status_note == "needs a human plan"


@pytest.mark.asyncio
async def test_escalation_broadcast_flags_active_owner(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=65,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.escalate(db, item, "owner_idle_timeout")

    message = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.kind == "broadcast",
                MailMessage.payload["kind"].as_string() == "github_dispatch_escalation",
            )
        )
    ).scalar_one()
    assert message.payload["owner_may_be_active"] is True
    assert "Do NOT retry" in message.body_markdown


@pytest.mark.asyncio
async def test_escalation_broadcast_no_active_owner_for_pending_item(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=66,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.escalate(db, item, "plan_blocked")

    message = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.kind == "broadcast",
                MailMessage.payload["kind"].as_string() == "github_dispatch_escalation",
            )
        )
    ).scalar_one()
    assert message.payload["owner_may_be_active"] is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_repeat_escalation_preserves_original_reason_and_broadcast():
    for check in (
        _exercise_escalate_preserves_first_reason_for_already_escalated_item,
        _exercise_escalate_same_reason_is_idempotent_for_already_escalated_item,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_escalate_preserves_first_reason_for_already_escalated_item(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=63,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="dispatch_label_removed",
        status_note="The dispatch label was removed.",
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()
    message_count = len((await db.execute(select(MailMessage))).scalars().all())

    await github_dispatch_service.escalate(db, item, "plan_blocked", "owner also blocked")

    await db.refresh(item)
    messages = (await db.execute(select(MailMessage))).scalars().all()
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "dispatch_label_removed"
    assert item.status_note == "The dispatch label was removed."
    assert len(messages) == message_count


async def _exercise_escalate_same_reason_is_idempotent_for_already_escalated_item(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=64,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="owner_offline",
        status_note="Owner heartbeat expired.",
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()
    message_count = len((await db.execute(select(MailMessage))).scalars().all())

    await github_dispatch_service.escalate(db, item, "owner_offline", "duplicate poll")

    await db.refresh(item)
    messages = (await db.execute(select(MailMessage))).scalars().all()
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "owner_offline"
    assert item.status_note == "Owner heartbeat expired."
    assert len(messages) == message_count


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_known_launch_failure_records_failed_attempt():
    async with _database() as db:
        await _exercise_dispatch_pending_marks_failed_launch_result_failed(db)
    await _exercise_known_launch_failure_releases_workspace()


async def _exercise_dispatch_pending_marks_failed_launch_result_failed(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=28,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _Item:
        status = "failed"
        error = "spawn failed"

    class _Result:
        launch_id = 103
        status = "completed_with_errors"
        items = [_Item()]

    async def fake_launcher(db_, preset_id, request):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        client=_LabelsClient(["area:backend"]),
        launcher=fake_launcher,
        labels={28: ["area:backend"]},
    )
    await db.refresh(item)
    assert item.dispatch_status == "failed"
    assert item.launch_id == 103


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_queues_when_slot_busy(db):
    preset, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    db.add(
        GithubWorkItem(
            scope_id=scope.id,
            issue_number=21,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="dispatched",
            owner_slot_id=backend.id,
        )
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=22,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    async def fake_launcher(db_, preset_id, request):
        raise AssertionError("should not launch a busy slot")

    await dispatch_ready(
        db,
        scope,
        slots,
        client=_LabelsClient(["area:backend"]),
        launcher=fake_launcher,
        labels={22: ["area:backend"]},
    )
    await db.refresh(item)
    assert item.dispatch_status == "pending"
    assert item.pending_reason == "queued_slot_busy"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_proceeds_with_only_standing_session(db, monkeypatch):
    async def keep_synthetic_session(_db, *, strict=False):
        return None

    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", keep_synthetic_session)
    monkeypatch.setattr(
        agent_mail_service,
        "_send_tmux_inbox_check",
        lambda session, nudge_prompt="check inbox": {
            "target": session.tmux_target,
            "prompt": nudge_prompt,
        },
    )
    preset, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    _, standing_session = await _create_live_slot_launch_session(
        db,
        preset,
        backend,
        target="standing:0.0",
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=42,
        issue_title="new work",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    launches = []

    class _Result:
        launch_id = 104

    async def fake_launcher(db_, preset_id, request):
        launches.append(request)
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={42: ["area:backend"]},
    )

    await db.refresh(item)
    assert len(launches) == 1
    assert launches[0].reuse_existing is True
    assert item.dispatch_status == "dispatched"
    assert item.owner_slot_id == backend.id
    assert item.pending_reason is None
    receipts = (
        await db.execute(
            select(MailReceipt).where(
                MailReceipt.member_id == standing_session.member_id
            )
        )
    ).scalars().all()
    assert len(receipts) == 1
    sessions = (
        await db.execute(
            select(MailAgentSession).where(MailAgentSession.team_slot_id == backend.id)
        )
    ).scalars().all()
    assert len(sessions) == 1


@pytest.mark.asyncio
async def test_dispatch_without_wakeable_session_keeps_issue_brief_for_spawn(db):
    _, slots, scope = await _team(db)
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=43,
        issue_title="spawn fallback",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    launches = []

    class _Result:
        launch_id = 105

    async def fake_launcher(db_, preset_id, request):
        launches.append(request)
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={43: ["area:backend"]},
    )

    assert len(launches) == 1
    prompt = launches[0].slot_prompt_overrides[backend.id]
    assert "Issue: #43 — spawn fallback" in prompt
    assert "Workspace: /tmp/r-ws-1" in prompt


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambiguous_slot_blocks_and_leases_nothing(db, monkeypatch):
    preset, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    await _seed_observed_panes(
        db,
        preset,
        owner,
        [("%1", "w:0.1"), ("%2", "w:0.2")],
    )
    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        lambda: [
            _pane(pane_id="%1", target="w:0.1", cwd=owner.repo_path),
            _pane(pane_id="%2", target="w:0.2", cwd=owner.repo_path),
        ],
    )
    assert len(await agent_mail_service.observed_sessions_for_slot(db, owner.id)) == 2
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=950,
        issue_title="ambiguous",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=_launcher_that_must_not_run,
        labels={950: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.dispatch_status == "pending"
    assert item.owner_slot_id == owner.id
    assert item.pending_reason == "queued_ambiguous_sessions"
    assert "w:0.1" in item.status_note and "w:0.2" in item.status_note
    leased = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id)
        )
    ).scalars().all()
    assert leased == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambiguous_check_resyncs_before_counting(db, monkeypatch):
    preset, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    member = await _seed_observed_panes(db, preset, owner, [("%1", "w:0.1")])
    db.add(
        MailAgentSession(
            member_id=member.id,
            provider=owner.provider,
            source="hook",
            session_key="hook:owner",
            cwd=owner.repo_path,
            pid=4242,
            team_preset_id=preset.id,
            team_slot_id=owner.id,
            mailbox_status="connected",
            last_seen_at=datetime.utcnow(),
        )
    )
    await db.commit()
    assert len(await agent_mail_service.observed_sessions_for_slot(db, owner.id)) == 1
    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        lambda: [
            _pane(pane_id="%1", target="w:0.1", cwd=owner.repo_path),
            _pane(pane_id="%2", target="w:0.2", cwd=owner.repo_path),
        ],
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=951,
        issue_title="fresh ambiguity",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=_launcher_that_must_not_run,
        labels={951: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.pending_reason == "queued_ambiguous_sessions"
    assert len(await agent_mail_service.observed_sessions_for_slot(db, owner.id)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_discovery_failure_with_known_session_prevents_a_new_launch():
    for check in (
        _exercise_ambiguous_check_holds_when_discovery_loses_known_session,
        _exercise_ambiguous_check_holds_when_discovery_raises,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await check(db, monkeypatch)


async def _exercise_ambiguous_check_holds_when_discovery_loses_known_session(db, monkeypatch):
    preset, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    await _seed_observed_panes(db, preset, owner, [("%1", "w:0.1")])
    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        lambda: [],
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=952,
        issue_title="lost pane",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=_launcher_that_must_not_run,
        labels={952: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.pending_reason == "queued_ambiguous_sessions"
    leased = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id)
        )
    ).scalars().all()
    assert leased == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambiguity_gate_is_stable_when_discovery_blips(db, monkeypatch):
    """Two consecutive failed discoveries must not become permission to dispatch."""
    preset, slots, scope = await _team(db)
    slot = slots[0]
    member = await agent_mail_service.get_or_create_slot_member(db, slot)
    db.add(
        MailAgentSession(
            member_id=member.id,
            team_preset_id=slot.preset_id,
            team_slot_id=slot.id,
            source="observed",
            provider=slot.provider,
            session_key="tmux:%1",
            pane_id="%1",
            tmux_target="live:0.0",
            cwd=slot.repo_path,
            pid=os.getpid(),
            mailbox_status="observed",
            last_seen_at=datetime.utcnow(),
        )
    )
    await db.commit()

    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions", lambda: []
    )

    first = await github_dispatch_service._session_ambiguity_note(db, slot.id)
    second = await github_dispatch_service._session_ambiguity_note(db, slot.id)

    assert len(await agent_mail_service.observed_sessions_for_slot(db, slot.id)) == 1
    assert first is None
    assert second == first


async def _exercise_ambiguous_check_holds_when_discovery_raises(db, monkeypatch):
    """strict=True converts a discovery exception into a hold, not a dispatch."""
    preset, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    await _seed_observed_panes(db, preset, owner, [("%1", "w:0.1")])

    def raises_like_a_failed_fork():
        raise OSError(12, "Cannot allocate memory")

    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        raises_like_a_failed_fork,
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=954,
        issue_title="discovery exploded",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=_launcher_that_must_not_run,
        labels={954: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.pending_reason == "queued_ambiguous_sessions"
    assert len(await agent_mail_service.observed_sessions_for_slot(db, owner.id)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambiguous_check_allows_one_nudgeable_pane(db, monkeypatch):
    preset, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    await _seed_observed_panes(db, preset, owner, [("%1", "w:0.1")])
    monkeypatch.setattr(
        "app.services.agent_mail_service.discover_agent_sessions",
        lambda: [_pane(pane_id="%1", target="w:0.1", cwd=owner.repo_path)],
    )
    monkeypatch.setattr(
        agent_mail_service,
        "_send_tmux_inbox_check",
        lambda session, nudge_prompt="check inbox": {
            "target": session.tmux_target,
            "prompt": nudge_prompt,
        },
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=953,
        issue_title="one pane",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _Result:
        launch_id = 953

    async def successful_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=successful_launcher,
        labels={953: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.pending_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ambiguous_check_allows_empty_slot_to_spawn(db):
    _, slots, scope = await _team(db)
    owner = next(slot for slot in slots if slot.display_name == "Backend SME")
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=954,
        issue_title="empty slot",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _Result:
        launch_id = 954

    async def successful_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=successful_launcher,
        labels={954: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.owner_slot_id == owner.id
    assert item.dispatch_status == "dispatched"
    assert item.pending_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_queues_when_scope_concurrency_cap_reached(db):
    preset, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 1
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    db.add(
        GithubWorkItem(
            scope_id=scope.id,
            issue_number=29,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="dispatched",
            owner_slot_id=slots[0].id,
        )
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=31,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    async def fake_launcher(db_, preset_id, request):
        raise AssertionError("repo cap should queue before launch")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={31: ["area:backend"]},
    )
    await db.refresh(item)
    assert backend.id != slots[0].id
    assert item.owner_slot_id is None
    assert item.dispatch_status == "pending"
    assert item.pending_reason == "queued_repo_cap"


def test_available_memory_mb_reads_memavailable(monkeypatch):
    meminfo = "MemTotal:       16384000 kB\nMemAvailable:    6144000 kB\n"
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: StringIO(meminfo))

    assert GithubDispatchService()._available_memory_mb() == 6000


@pytest.mark.asyncio
@pytest.mark.parametrize("override,available", [(False, 2999), (True, 3999)])
async def test_dispatch_queues_when_available_memory_below_floor(db, monkeypatch, override, available):
    if override:
        from app.services import host_settings
        monkeypatch.setattr(host_settings, "_overrides", {"memory_min_mb": 4000})
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=45,
        issue_title="memory-heavy work",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: available)

    async def fake_launcher(db_, preset_id, request):
        raise AssertionError("should not launch below the memory floor")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={45: ["area:backend"]},
    )

    await db.refresh(item)
    assert item.dispatch_status == "pending"
    assert item.pending_reason == "queued_low_memory"


@pytest.mark.asyncio
@pytest.mark.parametrize("hold,available", [(True, 3001), (False, 1)])
async def test_dispatch_proceeds_when_available_memory_above_floor(db, monkeypatch, hold, available):
    if not hold:
        from app.services import host_settings
        monkeypatch.setattr(host_settings, "_overrides", {"hold_memory": False})
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=46,
        issue_title="memory-safe work",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: available)
    launches = []

    class _Result:
        launch_id = 106

    async def fake_launcher(db_, preset_id, request):
        launches.append(request)
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={46: ["area:backend"]},
    )

    await db.refresh(item)
    assert len(launches) == 1
    assert item.dispatch_status == "dispatched"
    assert item.pending_reason is None


@pytest.mark.asyncio
async def test_dispatch_fails_open_when_available_memory_unknown(db, monkeypatch):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=47,
        issue_title="portable dispatch",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: None)
    launches = []

    class _Result:
        launch_id = 107

    async def fake_launcher(db_, preset_id, request):
        launches.append(request)
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={47: ["area:backend"]},
    )

    await db.refresh(item)
    assert len(launches) == 1
    assert item.dispatch_status == "dispatched"
    assert item.pending_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_concurrency_ignores_human_review_and_escalated_items(db):
    preset, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 1
    backend = next(slot for slot in slots if slot.display_name == "Backend SME")
    db.add_all(
        [
            GithubWorkItem(
                scope_id=scope.id,
                issue_number=32,
                issue_title="x",
                issue_url="u",
                github_updated_at=datetime.utcnow(),
                dispatch_status="awaiting_human_review",
                owner_slot_id=backend.id,
            ),
            GithubWorkItem(
                scope_id=scope.id,
                issue_number=33,
                issue_title="x",
                issue_url="u",
                github_updated_at=datetime.utcnow(),
                dispatch_status="ready_for_review",
                owner_slot_id=backend.id,
            ),
            GithubWorkItem(
                scope_id=scope.id,
                issue_number=34,
                issue_title="x",
                issue_url="u",
                github_updated_at=datetime.utcnow(),
                dispatch_status="escalated",
                owner_slot_id=backend.id,
            ),
        ]
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=35,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _Result:
        launch_id = 104

    async def fake_launcher(db_, preset_id, request):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={35: ["area:backend"]},
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.owner_slot_id == backend.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_approval_round_cap_escalates(db, monkeypatch):
    preset, slots, scope = await _team(db)
    scope.max_approval_rounds = 3
    owner = MailTeamMember(
        identity_key="slot:approval-owner",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Owner",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
    )
    db.add(owner)
    await db.flush()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=30,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
        dispatch_nonce="approval-round-nonce",
        approval_round_count=1,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.apply_approval_decision(
        db,
        item,
        scope,
        decision="rejected",
        approval_round=1,
        dispatch_nonce=item.dispatch_nonce,
        owner_member_id=owner.id,
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.approval_round_count == 2
    await github_dispatch_service.apply_approval_decision(
        db,
        item,
        scope,
        decision="rejected",
        approval_round=2,
        dispatch_nonce=item.dispatch_nonce,
        owner_member_id=owner.id,
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.approval_round_count == 3
    await github_dispatch_service.apply_approval_decision(
        db,
        item,
        scope,
        decision="rejected",
        approval_round=3,
        dispatch_nonce=item.dispatch_nonce,
        owner_member_id=owner.id,
    )
    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "approval_rounds_exhausted"
    assert item.approval_round_count == 3


@pytest.mark.asyncio
async def test_escalation_creates_agent_mail_broadcast(db, monkeypatch):
    preset, slots, scope = await _team(db)
    scope.max_approval_rounds = 1
    owner = MailTeamMember(
        identity_key="slot:approval-owner-broadcast",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Owner",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
    )
    architect = MailTeamMember(
        identity_key="slot:1",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Architect",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[0].id,
    )
    unrelated = MailTeamMember(
        identity_key="repo:unrelated-escalation",
        repo_id="unrelated",
        repo_path="/tmp/unrelated",
        repo_name="unrelated",
        display_name="Unrelated",
    )
    db.add_all(
        [
            owner,
            architect,
            unrelated,
        ]
    )
    await db.flush()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=36,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
        dispatch_nonce="approval-broadcast-nonce",
        approval_round_count=1,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.apply_approval_decision(
        db,
        item,
        scope,
        decision="rejected",
        approval_round=1,
        dispatch_nonce=item.dispatch_nonce,
        owner_member_id=owner.id,
    )

    messages = (await db.execute(select(MailMessage))).scalars().all()
    broadcast = next(message for message in messages if message.kind == "broadcast")
    assert "approval_rounds_exhausted" in (broadcast.subject or "")
    assert broadcast.audience_type == "work_item"
    assert broadcast.audience_id == str(item.id)
    recipients = (
        await db.execute(
            select(MailReceipt.member_id).where(MailReceipt.message_id == broadcast.id)
        )
    ).scalars().all()
    assert set(recipients) == {owner.id, architect.id}


@pytest.mark.asyncio
async def test_escalation_state_persists_when_notification_fails(db, monkeypatch):
    preset, slots, scope = await _team(db)
    scope.max_approval_rounds = 1
    owner = MailTeamMember(
        identity_key="slot:approval-owner-failure",
        repo_id="r",
        repo_path="/tmp/r",
        repo_name="r",
        display_name="Owner",
        participant_kind="team_slot",
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
    )
    db.add(owner)
    await db.flush()
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=37,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
        dispatch_nonce="approval-failure-nonce",
        approval_round_count=1,
    )
    db.add(item)
    await db.commit()

    async def fail_broadcast(
        db_, item_, reason, note, *, owner_may_be_active=False
    ):
        raise RuntimeError("mail down")

    monkeypatch.setattr(
        github_dispatch_service,
        "_send_escalation_broadcast",
        fail_broadcast,
    )

    await github_dispatch_service.apply_approval_decision(
        db,
        item,
        scope,
        decision="rejected",
        approval_round=1,
        dispatch_nonce=item.dispatch_nonce,
        owner_member_id=owner.id,
    )

    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "approval_rounds_exhausted"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_two_phase_handoff(db, monkeypatch, held):
    config_calls = []
    revoked = []

    async def config_runner(args):
        config_calls.append(args)
        return 0, ""

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)

    async def revoke(scope, workspace, *, owner_slot_id):
        revoked.append((workspace.lease_token, owner_slot_id))
        return True

    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=40,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=architect.id,
        routing_method="label",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{architect.id}/issue-40-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=2,
        ack_received_at=datetime.utcnow(),
        ack_approver_member_id=55,
        ack_evidence_message_id=56,
        ack_enforcement_epoch=1,
        ack_approval_round=2,
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path="/tmp/handoff-workspace",
        leased_item_id=item.id,
        lease_token="lease-kept",
        leased_owner_pid=101,
        leased_owner_proc_start="1001",
    )
    db.add(workspace)
    await db.commit()

    blocked = held
    monkeypatch.setattr(github_dispatch_service, "_host_wait_reason", lambda **_: "queued_low_disk" if blocked else None)
    await github_dispatch_service.initiate_handoff(
        db, item, scope, initiating_slot_id=architect.id, target_slot_id=backend.id,
    )
    await db.refresh(item)
    if held:
        assert item.handoff_state == "queued" and item.owner_slot_id == architect.id
        await github_dispatch_service._advance_queued_handoffs(db, scope, require_autonomy=False)
        assert item.handoff_state == "queued"
        blocked = False
        await github_dispatch_service._advance_queued_handoffs(db, scope, require_autonomy=False)
        await db.refresh(item)
    assert item.handoff_state == "pending"
    assert item.handoff_target_slot_id == backend.id
    assert item.owner_slot_id == architect.id

    with pytest.raises(ValueError):
        await github_dispatch_service.accept_handoff(
            db,
            item,
            architect.id,
            accepting_pane_pid=101,
            accepting_pane_proc_start="1001",
        )

    if held:
        blocked = True
        with pytest.raises(ResumeAttemptError) as refusal:
            await github_dispatch_service.accept_handoff(db, item, backend.id,
                accepting_pane_pid=202, accepting_pane_proc_start="2002")
        assert refusal.value.block_code == "queued_low_disk"
        await db.rollback()
        await db.refresh(item)
        await db.refresh(workspace)
        await db.refresh(architect)
        await db.refresh(backend)
        await db.refresh(scope)
        assert item.handoff_state == "queued" and item.owner_slot_id == architect.id
        assert workspace.lease_token == "lease-kept" and not revoked
        blocked = False
        await github_dispatch_service._advance_queued_handoffs(db, scope, require_autonomy=False)
        await db.refresh(item)
        assert item.handoff_state == "pending"
    await github_dispatch_service.accept_handoff(
        db, item, backend.id, accepting_pane_pid=202, accepting_pane_proc_start="2002",
    )
    await db.refresh(item)
    assert item.owner_slot_id == backend.id
    assert item.handoff_state == "accepted"
    assert item.handoff_target_slot_id is None
    assert item.routing_method == "reassigned"
    assert item.dispatch_nonce == "0123456789abcdef"
    assert item.dispatch_head_ref.endswith("0123456789abcdef")
    assert item.approval_round_count == 2
    assert item.ack_received_at is None
    assert item.ack_approver_member_id is None
    assert item.ack_evidence_message_id is None
    assert item.ack_enforcement_epoch is None
    assert item.ack_approval_round is None
    await db.refresh(workspace)
    assert workspace.lease_token == "lease-kept"
    assert workspace.leased_owner_pid == 202
    assert workspace.leased_owner_proc_start == "2002"
    assert workspace.lease_last_owner_contact_at is not None
    assert revoked == [("lease-kept", architect.id)]
    assert any(
        call[-2:] == ["user.name", "Backend SME (Synth City agent)"]
        for call in config_calls
    )
    target_member = (
        await db.execute(
            select(MailTeamMember).where(MailTeamMember.team_slot_id == backend.id)
        )
    ).scalar_one()
    handoff_messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == target_member.id,
                MailMessage.subject.like("GitHub dispatch handoff:%"),
            )
        )
    ).scalars().all()
    assert len(handoff_messages) == (2 if held else 1)  # the hold refused the first offer
    for handoff_message in handoff_messages:
        assert "Do not work" in handoff_message.body_markdown
        assert "wait for a 200 response" in handoff_message.body_markdown


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_supersedes_the_former_owners_continuation_authority():
    for check in (
        _exercise_handoff_supersedes_active_continuation_and_requires_fresh_scope,
        _exercise_handoff_supersedes_pending_continuation_authority,
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await check(db, monkeypatch)


async def _exercise_handoff_supersedes_active_continuation_and_requires_fresh_scope(
    db, monkeypatch
):
    async def config_runner(_args):
        return 0, ""

    async def revoke(*_args, **_kwargs):
        return True

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    _preset, slots, scope = await _team(db)
    old_owner, target = slots[:2]
    item, workspace, revision, _member = await _active_continuation(
        db,
        scope,
        old_owner,
        issue_number=45,
        activated_at=datetime.utcnow(),
        owner_contact_at=datetime.utcnow(),
    )
    item.handoff_state = "pending"
    item.handoff_target_slot_id = target.id
    await db.commit()

    await github_dispatch_service.accept_handoff(
        db,
        item,
        target.id,
        accepting_pane_pid=202,
        accepting_pane_proc_start="2002",
    )

    await db.refresh(item)
    await db.refresh(workspace)
    await db.refresh(revision)
    assert item.owner_slot_id == target.id
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert item.active_scope_revision == 1
    assert item.pr_number == 45
    assert item.dispatch_nonce == "nonce-45"
    assert "fresh revision" in item.status_note
    assert revision.status == "superseded"
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "t1"
    assert workspace.leased_owner_pid == 202


async def _exercise_handoff_supersedes_pending_continuation_authority(db, monkeypatch):
    async def config_runner(_args):
        return 0, ""

    async def revoke(*_args, **_kwargs):
        return True

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    _preset, slots, scope = await _team(db)
    old_owner, target = slots[:2]
    item, workspace, revision, owner_member = await _active_continuation(
        db,
        scope,
        old_owner,
        issue_number=46,
        activated_at=datetime.utcnow(),
        owner_contact_at=datetime.utcnow(),
    )
    target_member = await _create_registered_slot_member(db, target)
    item.dispatch_status = "escalated"
    item.escalation_reason = "retry_count_exhausted"
    item.active_scope_revision = 0
    item.handoff_state = "pending"
    item.handoff_target_slot_id = target.id
    revision.status = "proposed"
    root = MailMessage(
        kind="context_request",
        sender_member_id=owner_member.id,
        recipient_member_id=target_member.id,
        body_markdown=revision.summary,
        payload={"request_kind": "continuation"},
        request_status="pending",
    )
    db.add(root)
    await db.flush()
    approval = GithubApprovalRequest(
        work_item_id=item.id,
        request_kind="continuation",
        dispatch_nonce=item.dispatch_nonce,
        approval_round=item.approval_round_count,
        owner_member_id=owner_member.id,
        leader_member_id=target_member.id,
        request_message_id=root.id,
        scope_revision_id=revision.id,
        request_fingerprint="pending-continuation",
        status="pending",
    )
    db.add(approval)
    await db.flush()
    revision.approval_request_id = approval.id
    await decision_waits.record_wait_started(db, approval, source="test")
    await db.commit()

    await github_dispatch_service.accept_handoff(
        db,
        item,
        target.id,
        accepting_pane_pid=202,
        accepting_pane_proc_start="2002",
    )
    # #1239: the superseded request's decision wait ends with it, unattributed.
    assert [(row.after_values["wait_outcome"], row.after_values["answered_by_member_id"]) for row in (
        await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == decision_waits.ENDED))
    ).all()] == [("superseded", None)]

    await db.refresh(item)
    await db.refresh(workspace)
    await db.refresh(revision)
    await db.refresh(approval)
    await db.refresh(root)
    assert item.owner_slot_id == target.id
    assert item.dispatch_status == "escalated"
    assert revision.status == "superseded"
    assert approval.status == "superseded"
    assert root.request_status == "superseded"
    assert await github_approval_service.current_pending(db, item.id) is None
    assert workspace.lease_token == "t1"
    assert workspace.leased_owner_pid == 202


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_config_failure_keeps_old_owner_and_identity(db, monkeypatch):
    _, slots, scope = await _team(db)
    old_owner, target = slots[:2]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=41,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=old_owner.id,
        handoff_state="pending",
        handoff_target_slot_id=target.id,
        dispatch_nonce="nonce",
        dispatch_head_ref="deck/preserved",
        dispatch_base_ref="origin/master",
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path="/tmp/handoff-failure",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-kept",
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    workspace_id = workspace.id
    old_owner_id = old_owner.id
    target_id = target.id
    restored = False

    async def snapshot(_workspace):
        return object()

    async def fail_identity(*args, **kwargs):
        raise RuntimeError("config failed")

    async def restore(_workspace, _snapshot):
        nonlocal restored
        restored = True

    monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", snapshot)
    monkeypatch.setattr(github_workspace_service, "apply_slot_identity", fail_identity)
    monkeypatch.setattr(github_workspace_service, "restore_worktree_config", restore)

    with pytest.raises(ValueError, match="handoff identity update failed"):
        await github_dispatch_service.accept_handoff(
            db,
            item,
            target_id,
            accepting_pane_pid=202,
            accepting_pane_proc_start="2002",
        )

    fresh_item = await db.get(GithubWorkItem, item_id)
    fresh_workspace = await db.get(GithubWorkspace, workspace_id)
    assert fresh_item.owner_slot_id == old_owner_id
    assert fresh_item.handoff_state == "pending"
    assert fresh_item.dispatch_head_ref == "deck/preserved"
    assert fresh_workspace.lease_token == "lease-kept"
    assert restored is True


class _OfferedHandoff:
    """#3713. A pending handoff with a push credential of the old owner that is still open. ``held`` is the host hold."""

    def __init__(self, db, monkeypatch):
        self.db, self.held, self.confirms, self.steps = db, False, True, []
        self.at = {}  # what happens at a step: "audit", "revoke" or "identity"
        self.mail = AsyncMock()
        monkeypatch.setattr(agent_mail_service, "send_direct_message", self.mail)
        monkeypatch.setattr(github_dispatch_service, "_host_wait_reason",
                            lambda **_: "queued_low_disk" if self.held else None)
        monkeypatch.setattr(github_app_auth_service, "revoke_cached_repository_token", self._revoke)
        monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", AsyncMock(return_value="old identity"))
        monkeypatch.setattr(github_workspace_service, "apply_slot_identity", lambda *_, **__: self._step("identity"))
        monkeypatch.setattr(github_workspace_service, "restore_worktree_config", lambda *_: self._step("restore"))
        from app.services import factory_audit_service as audit

        record = audit.record_event

        async def recorded(*args, **kwargs):
            await record(*args, **kwargs)
            if kwargs["event_kind"] == "handoff_acceptance":
                await self._step("audit")

        monkeypatch.setattr(audit, "record_event", recorded)

    async def create(self):
        _, (self.owner, self.target), self.scope = await _team(self.db)
        self.scope.github_auth_mode, self.scope.github_app_installation_id = "app", 55
        self.item = GithubWorkItem(scope_id=self.scope.id, issue_number=45, issue_title="x", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=self.owner.id,
            handoff_state="pending", handoff_target_slot_id=self.target.id, dispatch_nonce="nonce")
        self.db.add(self.item)
        await self.db.flush()
        self.expiry = datetime.utcnow() + timedelta(minutes=30)
        self.workspace = await _lease_for(self.db, self.scope, self.item, push_token_expires_at=self.expiry)
        self.ids = self.owner.id, self.target.id
        return self

    async def _step(self, name):
        self.steps.append(name)
        if name in self.at:
            await self.at[name]()

    async def _revoke(self, *_args, **_kwargs):
        await self._step("revoke")
        confirmed, self.confirms = self.confirms, False  # the token is in the cache once
        return confirmed

    async def hold(self):
        self.held = True

    async def refresh(self):
        await self.db.rollback()
        for row in (self.item, self.workspace, self.scope, self.owner, self.target):
            await self.db.refresh(row)

    async def accept(self):
        try:
            await github_dispatch_service.accept_handoff(self.db, self.item, self.ids[1], accepting_pane_pid=202,
                accepting_pane_proc_start="2002", actor=derive_actor(actor_kind="member", member_id=1, session_id=1))
        finally:
            await self.refresh()

    async def rounds(self):
        for _ in range(3):
            await dispatch_ready(self.db, self.scope, [self.owner, self.target])
            await self.refresh()

    def state(self):
        return self.item.handoff_state, self.item.owner_slot_id, self.item.handoff_target_slot_id


@pytest_asyncio.fixture
async def offered(db, monkeypatch):
    return await _OfferedHandoff(db, monkeypatch).create()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("hold_at", ["start", "audit", "revoke", "identity"])
async def test_a_handoff_that_a_hold_refused_is_offered_again_once(offered, hold_at):
    """#3713. Refused by each check of the hold, in two holds. After each hold there is one new offer."""
    owner, target = offered.ids
    for hold in (1, 2):
        offered.steps.clear()
        offered.at = {hold_at: offered.hold}
        offered.held = hold_at == "start"
        with pytest.raises(ValueError, match="The host holds new work. The handoff is queued") as refused:
            await offered.accept()
        assert isinstance(refused.value, HandoffExternalEffectError) == (hold_at in ("revoke", "identity"))
        assert offered.steps == {"start": [], "audit": ["audit"]}.get(hold_at, ["audit", "revoke", "identity", "restore"])
        assert offered.state() == ("queued", owner, target) and offered.workspace.lease_token == "t1"
        assert offered.workspace.leased_owner_pid is None
        assert offered.item.handoff_expires_at == offered.item.updated_at + timedelta(minutes=30)
        assert await github_dispatch_service.slot_is_busy(offered.db, target)
        await offered.rounds()
        assert offered.state() == ("queued", owner, target) and offered.mail.await_count == hold - 1
        offered.held = False
        await offered.rounds()
        assert offered.state() == ("pending", owner, target) and offered.mail.await_count == hold
    offered.at = {}
    await offered.accept()
    assert offered.state() == ("accepted", target, None)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["hold", "identity", "cancelled", "restore"])
async def test_a_confirmed_revocation_outlives_the_refused_acceptance(offered, failure):
    """#3713. The token is no longer in the cache, so only the kept fact proves the revocation to the next acceptance."""
    async def fail():
        raise asyncio.CancelledError if failure == "cancelled" else RuntimeError("config failed")

    async def fail_restore():
        raise GithubWorkspaceConfigError("config failed")

    offered.at = {"identity": offered.hold if failure == "hold" else fail}
    if failure == "restore":
        offered.at["restore"] = fail_restore
    with pytest.raises(asyncio.CancelledError if failure == "cancelled" else HandoffExternalEffectError):
        await offered.accept()
    assert offered.steps[-1] == "restore" and offered.workspace.push_token_expires_at is None
    assert offered.state() == ("queued" if failure == "hold" else "pending", *offered.ids)
    offered.at, offered.held = {}, False
    await offered.rounds()
    await offered.accept()
    assert offered.state() == ("accepted", offered.ids[1], None)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unconfirmed", "new token", "new lease", "write fails"])
async def test_only_a_confirmed_revocation_of_this_lease_is_kept(offered, monkeypatch, caplog, change):
    """#3713. Everything else keeps the time until which a push credential can be open."""
    later = offered.expiry + timedelta(minutes=5)

    async def replaced():
        # Another controller, after the rollback of this one.
        rollback = offered.db.rollback

        async def rolled_back():
            monkeypatch.setattr(offered.db, "rollback", rollback)
            await rollback()
            await offered.db.execute(update(GithubWorkspace).where(GithubWorkspace.id == workspace_id).values(
                {"push_token_expires_at": later} if change == "new token" else {"lease_token": "t2"}))
            await offered.db.commit()

        monkeypatch.setattr(offered.db, "rollback", rolled_back)
        raise RuntimeError("config failed")

    async def write_fails():
        execute = offered.db.execute

        async def failing(statement, *args, **kwargs):
            if getattr(statement, "is_update", False) and statement.table.name == GithubWorkspace.__tablename__:
                raise OperationalError("update", {}, Exception("disk full"))
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(offered.db, "execute", failing)
        raise RuntimeError("config failed")

    workspace_id = offered.workspace.id
    if change == "unconfirmed":
        offered.confirms = False
        with pytest.raises(GithubWorkspaceCredentialRevokeError):
            await offered.accept()
    else:
        offered.at = {"identity": write_fails if change == "write fails" else replaced}
        with pytest.raises(HandoffExternalEffectError, match="handoff identity update failed"):
            await offered.accept()
    assert offered.steps[-1] == "restore"
    assert offered.workspace.push_token_expires_at == (later if change == "new token" else offered.expiry)
    assert ("could not be kept" in caplog.text) == (change == "write fails")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"handoff_state": None, "handoff_target_slot_id": None}, {"handoff_target_slot_id": "owner"}, {"dispatch_nonce": "new"},
    {"retry_requested_at": datetime(2026, 1, 1)}, {"dispatch_status": "merged"}, {"escalation_reason": "review_rounds_exhausted"},
], ids=["ended", "target", "attempt", "retry", "finished", "review stop"])
async def test_a_refused_handoff_is_queued_only_while_the_queue_can_offer_it(offered, monkeypatch, change):
    """#3713. A change at the same moment is not overwritten, and the answer does not promise a new offer."""
    change = {name: offered.ids[0] if value == "owner" else value for name, value in change.items()}
    item_id = offered.item.id
    rollback = offered.db.rollback

    async def rolled_back():
        monkeypatch.setattr(offered.db, "rollback", rollback)
        await rollback()
        await offered.db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(change))
        await offered.db.commit()

    monkeypatch.setattr(offered.db, "rollback", rolled_back)
    offered.held = True
    with pytest.raises(ResumeAttemptError, match="^The host holds new work$"):
        await offered.accept()
    assert {name: getattr(offered.item, name) for name in change} == change
    assert offered.item.handoff_state == change.get("handoff_state", "pending")
    assert offered.item.handoff_expires_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_refused_handoff_that_cannot_be_queued_stays_offered(offered, monkeypatch, caplog):
    """#3713. The write fails: nothing of it stays, the hold is still the answer, and it promises no new offer."""
    failed = OperationalError("insert", {}, Exception("disk full"))
    monkeypatch.setattr(github_dispatch_service, "_record_handoff_reassignment", AsyncMock(side_effect=failed))
    offered.held = True
    with pytest.raises(ResumeAttemptError, match="^The host holds new work$") as refused:
        await offered.accept()
    assert refused.value.block_code == "queued_low_disk" and "not queued after the hold" in caplog.text
    assert offered.state() == ("pending", *offered.ids) and offered.item.handoff_expires_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_cas_loss_does_not_revoke_the_current_lease(db, monkeypatch):
    _, slots, scope = await _team(db)
    old_owner, target = slots[:2]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=43,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=old_owner.id,
        handoff_state="pending",
        handoff_target_slot_id=target.id,
        dispatch_nonce="nonce",
        dispatch_head_ref="deck/preserved",
        dispatch_base_ref="origin/master",
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path="/tmp/handoff-race",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-kept",
    )
    db.add(workspace)
    await db.commit()
    revoked = []

    async def config_runner(_args):
        return 0, ""

    async def revoke(*args, **kwargs):
        revoked.append((args, kwargs))
        return True

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    await db.execute(
        update(GithubWorkItem)
        .where(GithubWorkItem.id == item.id)
        .values(owner_slot_id=target.id)
        .execution_options(synchronize_session=False)
    )
    await db.commit()

    with pytest.raises(ValueError, match="handoff state changed"):
        await github_dispatch_service.accept_handoff(
            db,
            item,
            target.id,
            accepting_pane_pid=202,
            accepting_pane_proc_start="2002",
        )

    await db.refresh(workspace)
    assert workspace.lease_token == "lease-kept"
    assert revoked == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_refreshes_quarantine_after_waiting_for_config_lock(
    db, monkeypatch
):
    _, slots, scope = await _team(db)
    scope.github_auth_mode = "app"
    scope.github_app_installation_id = 55
    old_owner, target = slots[:2]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=44,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=old_owner.id,
        handoff_state="pending",
        handoff_target_slot_id=target.id,
        dispatch_nonce="nonce",
        dispatch_head_ref="deck/preserved",
        dispatch_base_ref="origin/master",
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path="/tmp/handoff-quarantine-race",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-kept",
    )
    db.add(workspace)
    await db.commit()
    item_id = item.id
    old_owner_id = old_owner.id
    future_expiry = datetime.utcnow() + timedelta(minutes=30)
    await db.execute(
        update(GithubWorkspace)
        .where(GithubWorkspace.id == workspace.id)
        .values(push_token_expires_at=future_expiry)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    assert workspace.push_token_expires_at is None

    async def config_runner(_args):
        return 0, ""

    async def cache_miss(*_args, **_kwargs):
        return False

    monkeypatch.setattr(github_workspace_service, "_runner", config_runner)
    monkeypatch.setattr(
        "app.services.github_workspace_service.github_app_auth_service."
        "revoke_cached_repository_token",
        cache_miss,
    )

    with pytest.raises(GithubWorkspaceCredentialRevokeError):
        await github_dispatch_service.accept_handoff(
            db,
            item,
            target.id,
            accepting_pane_pid=202,
            accepting_pane_proc_start="2002",
        )

    await db.refresh(item)
    await db.refresh(workspace)
    assert item.id == item_id
    assert item.owner_slot_id == old_owner_id
    assert item.handoff_state == "pending"
    assert workspace.lease_token == "lease-kept"
    assert workspace.push_token_expires_at == future_expiry


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_cancellation_restores_identity_and_keeps_the_old_owner(
    db, monkeypatch
):
    _, slots, scope = await _team(db)
    old_owner, target = slots[:2]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=42,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        owner_slot_id=old_owner.id,
        handoff_state="pending",
        handoff_target_slot_id=target.id,
        dispatch_nonce="nonce",
        dispatch_head_ref="deck/preserved",
        dispatch_base_ref="origin/master",
    )
    db.add(item)
    await db.flush()
    workspace = GithubWorkspace(
        scope_id=scope.id,
        path="/tmp/handoff-cancelled",
        leased_item_id=item.id,
        leased_at=datetime.utcnow(),
        lease_token="lease-kept",
    )
    db.add(workspace)
    await db.commit()
    old_owner_id = old_owner.id
    restored = []
    snapshot = object()

    async def take_snapshot(_workspace):
        return snapshot

    async def cancel_identity(*args, **kwargs):
        raise asyncio.CancelledError

    async def restore(_workspace, restored_snapshot):
        restored.append(restored_snapshot)

    monkeypatch.setattr(
        github_workspace_service, "snapshot_worktree_config", take_snapshot
    )
    monkeypatch.setattr(
        github_workspace_service, "apply_slot_identity", cancel_identity
    )
    monkeypatch.setattr(github_workspace_service, "restore_worktree_config", restore)

    with pytest.raises(asyncio.CancelledError):
        await github_dispatch_service.accept_handoff(
            db,
            item,
            target.id,
            accepting_pane_pid=202,
            accepting_pane_proc_start="2002",
        )

    await db.refresh(item)
    await db.refresh(workspace)
    assert item.owner_slot_id == old_owner_id
    assert item.handoff_state == "pending"
    assert workspace.leased_owner_pid is None
    assert workspace.lease_token == "lease-kept"
    assert restored == [snapshot]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_reminder_for_terminal_lease_protects_credentials():
    for check in (
        _exercise_terminal_item_holding_a_lease_is_reminded,
        _exercise_lease_release_reminder_keeps_capability_and_path_private,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_terminal_item_holding_a_lease_is_reminded(db):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    _, workspace = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=920,
        dispatch_status="merged",
        owner_slot_id=slots[1].id,
    )

    reminded = await github_dispatch_service.remind_held_leases(db, scope)

    assert reminded == 1
    assert workspace.lease_release_reminded_at is not None


async def _exercise_lease_release_reminder_keeps_capability_and_path_private(db):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    await _leased_item_for_reminder(
        db,
        scope,
        issue_number=921,
        dispatch_status="completed",
        owner_slot_id=slots[1].id,
    )

    await github_dispatch_service.remind_held_leases(db, scope)

    message = (await db.execute(select(MailMessage))).scalars().one()
    assert "tok-921" not in message.body_markdown
    assert "workspace_path" not in message.payload
    assert "synth_city_get_work_item_context" in message.body_markdown
    assert "Reminder 1 of 4" in message.body_markdown


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_reminder_respects_backoff():
    async with _database() as db:
        await _exercise_lease_release_reminders_are_throttled(db)
    await _exercise_release_reminder_backoff_grows_with_a_large_grace()


async def _exercise_lease_release_reminders_are_throttled(db):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    now = datetime.utcnow()
    _, recent = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=922,
        dispatch_status="merged",
        owner_slot_id=slots[1].id,
        reminded_at=now,
    )
    _, expired = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=923,
        dispatch_status="merged",
        owner_slot_id=slots[1].id,
        reminded_at=now
        - timedelta(seconds=settings.github_nudge_grace_seconds + 60),
    )
    old_expired_stamp = expired.lease_release_reminded_at

    reminded = await github_dispatch_service.remind_held_leases(db, scope)

    assert reminded == 1
    assert recent.lease_release_reminded_at == now
    assert expired.lease_release_reminded_at > old_expired_stamp


@pytest.mark.asyncio
async def test_pending_retry_changes_release_reminder_wording(db):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    await _leased_item_for_reminder(
        db,
        scope,
        issue_number=924,
        dispatch_status="escalated",
        owner_slot_id=slots[1].id,
        retry_requested_at=datetime.utcnow(),
    )

    await github_dispatch_service.remind_held_leases(db, scope)

    message = (await db.execute(select(MailMessage))).scalars().one()
    assert "re-dispatch of this issue is queued behind this release" in message.body_markdown


@pytest.mark.asyncio
async def test_recoverable_escalation_does_not_receive_release_reminder():
    reason_rows = ('retry_count_exhausted', 'continuation_revision_exhausted')
    for reason in reason_rows:
        try:
            async with _database() as db:
                await _check_recoverable_escalation_does_not_receive_release_reminder(db, reason)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {reason=}")
            raise


async def _check_recoverable_escalation_does_not_receive_release_reminder(db, reason):
    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = True
    scope.continuation_enabled = True
    await _create_registered_slot_member(db, slots[1])
    item, workspace = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=928,
        dispatch_status="escalated",
        owner_slot_id=slots[1].id,
    )
    item.escalation_reason = reason
    item.pr_number = 928
    item.dispatch_nonce = "preserved-attempt"
    await db.commit()

    assert await github_dispatch_service.remind_held_leases(db, scope) == 0

    await db.refresh(workspace)
    assert workspace.lease_release_reminded_at is None
    assert (await db.execute(select(MailMessage))).scalars().all() == []


@pytest.mark.asyncio
async def test_non_recoverable_escalation_still_receives_release_reminder():
    rows = (
        ('dispatch_label_removed', 929, 'attempt'),
        ('retry_count_exhausted', None, 'attempt'),
        ('retry_count_exhausted', 929, None),
    )
    for reason, pr_number, dispatch_nonce in rows:
        try:
            async with _database() as db:
                await _check_non_recoverable_escalation_still_receives_release_reminder(db, reason, pr_number, dispatch_nonce)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {reason=}, {pr_number=}, {dispatch_nonce=}")
            raise


async def _check_non_recoverable_escalation_still_receives_release_reminder(db, reason, pr_number, dispatch_nonce):
    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = True
    scope.continuation_enabled = True
    await _create_registered_slot_member(db, slots[1])
    item, workspace = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=929,
        dispatch_status="escalated",
        owner_slot_id=slots[1].id,
    )
    item.escalation_reason = reason
    item.pr_number = pr_number
    item.dispatch_nonce = dispatch_nonce
    await db.commit()

    assert await github_dispatch_service.remind_held_leases(db, scope) == 1

    await db.refresh(workspace)
    assert workspace.lease_release_reminded_at is not None
    release_messages = (
        await db.execute(
            select(MailMessage).where(MailMessage.subject.like("Release needed:%"))
        )
    ).scalars().all()
    assert len(release_messages) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reminder_requires_both_terminal_item_and_lease():
    for check in (
        _exercise_non_terminal_item_holding_a_lease_is_not_reminded,
        _exercise_unleased_terminal_item_is_not_reminded,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_non_terminal_item_holding_a_lease_is_not_reminded(db):
    _, slots, scope = await _team(db)
    await _leased_item_for_reminder(
        db,
        scope,
        issue_number=925,
        dispatch_status="dispatched",
        owner_slot_id=slots[1].id,
    )

    assert await github_dispatch_service.remind_held_leases(db, scope) == 0


async def _exercise_unleased_terminal_item_is_not_reminded(db):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=926,
        issue_title="done",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="merged",
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()

    assert await github_dispatch_service.remind_held_leases(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_repeated_lease_release_reminders_never_escalate(db):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    item, workspace = await _leased_item_for_reminder(
        db,
        scope,
        issue_number=927,
        dispatch_status="merged",
        owner_slot_id=slots[1].id,
    )

    for count in range(1, 5):
        workspace.lease_release_reminded_at = datetime.utcnow() - timedelta(
            hours=2
        )
        await db.commit()
        assert await github_dispatch_service.remind_held_leases(db, scope) == 1
        assert workspace.lease_release_reminder_count == count

    for _ in range(3):
        workspace.lease_release_reminded_at -= timedelta(days=1)
        await db.commit()
        assert await GithubDispatchService().remind_held_leases(db, scope) == 0

    messages = (await db.scalars(select(MailMessage))).all()
    assert len(messages) == 4
    assert [m.payload["reminder_count"] for m in messages] == [1, 2, 3, 4]
    from app.models.database import FactoryAuditEvent
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "lease_reminder_capped"))).all()
    assert len(events) == 1

    assert item.dispatch_status == "merged"
    assert item.escalation_reason is None


@pytest.mark.asyncio
async def test_release_reminder_delays_grow_and_failed_mail_rolls_back(db, monkeypatch):
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    _, workspace = await _leased_item_for_reminder(
        db, scope, issue_number=930, dispatch_status="merged", owner_slot_id=slots[1].id,
    )
    assert await github_dispatch_service.remind_held_leases(db, scope) == 1
    workspace.lease_release_reminder_count = 2
    workspace.lease_release_reminded_at = datetime.utcnow() - timedelta(minutes=5)
    await db.commit()
    assert await github_dispatch_service.remind_held_leases(db, scope) == 0
    workspace.lease_release_reminded_at -= timedelta(hours=2)
    await db.commit()

    async def failed_send(*args, **kwargs):
        raise RuntimeError("synthetic Mail failure")

    monkeypatch.setattr(agent_mail_service, "send_message", failed_send)
    with pytest.raises(RuntimeError, match="synthetic Mail failure"):
        await github_dispatch_service.remind_held_leases(db, scope)
    await db.refresh(workspace)
    assert workspace.lease_release_reminder_count == 2
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == 1


async def _exercise_release_reminder_backoff_grows_with_a_large_grace():
    rows = ((None, 16000), (2000, 8000))
    for team_grace, delay in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    preset, slots, scope = await _team(db)
                    await _create_registered_slot_member(db, slots[1])
                    _, workspace = await _leased_item_for_reminder(
                        db, scope, issue_number=975, dispatch_status="merged", owner_slot_id=slots[1].id)
                    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 4000)
                    preset.github_nudge_grace_seconds = team_grace
                    workspace.lease_release_reminder_count = 2
                    workspace.lease_release_reminded_at = datetime.utcnow() - timedelta(seconds=delay - 60)
                    await db.commit()
                    assert await github_dispatch_service.remind_held_leases(db, scope) == 0
                    workspace.lease_release_reminded_at -= timedelta(seconds=120)
                    await db.commit()
                    assert await github_dispatch_service.remind_held_leases(db, scope) == 1
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_grace=}, {delay=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_initial_monitor_excludes_pr_bearing_active_continuation(db):
    preset, slots, scope = await _team(db)
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds
        + settings.github_nudge_grace_seconds
        + 60
    )
    item, _workspace, revision, _member = await _active_continuation(
        db,
        scope,
        slots[1],
        issue_number=940,
        activated_at=old,
        owner_contact_at=old,
    )

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={slots[0].id: "wakeable", slots[1].id: "wakeable"},
    )

    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is None
    assert item.continuation_nudged_at is None
    assert revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_monitor_uses_activation_and_owner_contact_clocks(db):
    _preset, slots, scope = await _team(db)
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds + 60
    )
    recent = datetime.utcnow()
    item, _workspace, revision, _member = await _active_continuation(
        db,
        scope,
        slots[1],
        issue_number=941,
        activated_at=recent,
        owner_contact_at=old,
    )
    item.continuation_nudged_at = old
    await db.commit()

    await github_dispatch_service.monitor_continuation(db, scope, slots)

    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "dispatched"
    assert item.continuation_nudged_at == old
    assert revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_monitor_nudges_once_then_escalates_without_reset(
    db, caplog
):
    caplog.set_level("DEBUG", logger="app.services.github_dispatch_service")
    _preset, slots, scope = await _team(db)
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds + 60
    )
    item, workspace, revision, member = await _active_continuation(
        db,
        scope,
        slots[1],
        issue_number=942,
        activated_at=old,
        owner_contact_at=old,
    )

    await github_dispatch_service.monitor_continuation(db, scope, slots)

    await db.refresh(item)
    assert item.continuation_nudged_at is not None
    assert item.dispatch_status == "dispatched"
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == member.id,
                MailMessage.subject.like("Continuation progress check:%"),
            )
        )
    ).scalars().all()
    assert len(messages) == 1

    item.continuation_nudged_at = datetime.utcnow() - timedelta(
        seconds=settings.github_nudge_grace_seconds + 5
    )
    await db.commit()
    await github_dispatch_service.monitor_continuation(db, scope, slots)

    await db.refresh(item)
    await db.refresh(workspace)
    await db.refresh(revision)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "owner_idle_timeout"
    assert item.pr_number == 942
    assert item.dispatch_nonce == "nonce-942"
    assert item.active_scope_revision == 1
    assert item.retry_count == 0
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "t1"
    assert revision.status == "superseded"
    actions = [
        record.monitor_action
        for record in caplog.records
        if hasattr(record, "monitor_action")
    ]
    assert actions == ["nudge_owner", "escalate_idle"]
    for record in caplog.records:
        if hasattr(record, "monitor_action"):
            assert record.monitor_name == "monitor_continuation"
            assert record.work_item_id == item.id
            assert record.active_scope_revision == 1
    assert "t1" not in caplog.text
    assert "pytest -q" not in caplog.text


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((
        (None, None, 240, None, False, False),
        (None, None, 960, 90, False, False),
    ), id="waiting"),
    pytest.param(((120, None, 240, None, True, False),), id="nudged"),
    pytest.param(((None, 60, 960, 90, False, True),), id="escalated"),
])
async def test_continuation_monitor_uses_team_idle_and_grace(rows):
    for team_idle, team_grace, age, nudge_age, nudged, escalated in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_continuation_monitor_uses_team_idle_and_grace(db, monkeypatch, team_idle, team_grace, age, nudge_age, nudged, escalated)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_idle=}, {team_grace=}, {age=}, {nudge_age=}, {nudged=}, {escalated=}")
            raise


async def _check_continuation_monitor_uses_team_idle_and_grace(db, monkeypatch, team_idle, team_grace, age, nudge_age, nudged, escalated):
    monkeypatch.setattr(settings, "github_owner_idle_timeout_seconds", 900)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 180)
    preset, slots, scope = await _team(db)
    preset.github_owner_idle_timeout_seconds = team_idle
    preset.github_nudge_grace_seconds = team_grace
    now = datetime.utcnow()
    anchor = now - timedelta(seconds=age)
    previous_nudge = None if nudge_age is None else now - timedelta(seconds=nudge_age)
    item, _, revision, _ = await _active_continuation(
        db, scope, slots[1], issue_number=943, activated_at=anchor, owner_contact_at=anchor)
    item.continuation_nudged_at = previous_nudge
    await db.commit()

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_continuation(db, scope, slots),
                                escalated, revision)

    await db.refresh(item)
    await db.refresh(revision)
    assert (item.continuation_nudged_at != previous_nudge) is nudged
    assert item.dispatch_status == ("escalated" if escalated else "dispatched")
    assert item.escalation_reason == ("owner_idle_timeout" if escalated else None)
    assert revision.status == ("superseded" if escalated else "active")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_idle_waits_if_gap_arrives_during_contact(db, monkeypatch):
    from app.services import host_time_away as away, native_owner_contact as native
    from tests.test_host_time_away import HOUR

    _preset, slots, scope = await _team(db)
    old = datetime.utcnow() - timedelta(hours=13)
    item, _, revision, _ = await _active_continuation(db, scope, slots[1], issue_number=944,
                                                     activated_at=old, owner_contact_at=old)
    item.continuation_nudged_at = old
    await db.commit()
    host, controller = await _timer_clock(db)
    monkeypatch.setattr(away, "time_away", controller)

    async def gap_during_contact(*args):
        host.sleep(13 * HOUR)
        return False

    monkeypatch.setattr(native, "renew_native_owner_contact", gap_during_contact)
    await github_dispatch_service.monitor_continuation(db, scope, slots)
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "dispatched" and revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_native_renewal_obeys_team_contact_window(tmp_path_factory):
    team_override_rows = (False, True)
    for team_override in team_override_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_native_renewal_obeys_team_contact_window(db, monkeypatch, tmp_path, team_override)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_override=}")
            raise


async def _check_native_renewal_obeys_team_contact_window(db, monkeypatch, tmp_path, team_override):
    from app.services import native_owner_contact as native
    from tests.agent_teams.test_factory_delivery_policy import native_fixture

    monkeypatch.setattr(settings, "github_owner_idle_timeout_seconds", 900)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 180)
    scope, item, workspace, revision, *_ = await native_fixture(db, monkeypatch, tmp_path)
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    if team_override:
        preset.github_owner_idle_timeout_seconds = 60
        preset.github_nudge_grace_seconds = 30
    await db.commit()
    contact = workspace.lease_last_owner_contact_at

    renewed = await native.renew_native_owner_contact(db, scope, item, workspace, revision)

    assert renewed == (not team_override)
    await db.refresh(workspace)
    assert (workspace.lease_last_owner_contact_at == contact) is team_override


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_native_renewal_refuses_changed_team_timer(tmp_path_factory):
    rows = (('github_owner_idle_timeout_seconds', 600), ('github_nudge_grace_seconds', 120))
    for field, seconds in rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_native_renewal_refuses_changed_team_timer(db, monkeypatch, tmp_path, field, seconds)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {field=}, {seconds=}")
            raise


async def _check_native_renewal_refuses_changed_team_timer(db, monkeypatch, tmp_path, field, seconds):
    from app.services import native_owner_contact as native
    from tests.agent_teams.test_factory_delivery_policy import native_fixture

    scope, item, workspace, revision, *_ = await native_fixture(db, monkeypatch, tmp_path)
    contact = workspace.lease_last_owner_contact_at
    preset_id = scope.preset_id
    observe = native.activity.observe_private_team

    async def change_timer(*args, **kwargs):
        result = await observe(*args, **kwargs)
        await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == preset_id)
                         .values(**{field: seconds}).execution_options(synchronize_session=False))
        await db.commit()
        return result

    monkeypatch.setattr(native.activity, "observe_private_team", change_timer)
    assert not await native.renew_native_owner_contact(db, scope, item, workspace, revision)
    await db.refresh(workspace)
    assert workspace.lease_last_owner_contact_at == contact


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_monitor_nudge_recovers_after_mail_commit_crash(
    db, monkeypatch
):
    _preset, slots, scope = await _team(db)
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds + 60
    )
    item, _workspace, _revision, member = await _active_continuation(
        db,
        scope,
        slots[1],
        issue_number=943,
        activated_at=old,
        owner_contact_at=old,
    )
    original_notify = github_dispatch_service.notify_owner
    crashed = False

    async def commit_mail_then_crash(*args, **kwargs):
        nonlocal crashed
        await original_notify(*args, **kwargs)
        if not crashed:
            crashed = True
            raise RuntimeError("crash after durable nudge")

    monkeypatch.setattr(
        github_dispatch_service,
        "notify_owner",
        commit_mail_then_crash,
    )

    with pytest.raises(RuntimeError, match="crash after durable nudge"):
        await github_dispatch_service.monitor_continuation(db, scope, slots)
    await db.refresh(item)
    assert item.continuation_nudged_at is None

    await github_dispatch_service.monitor_continuation(db, scope, slots)

    await db.refresh(item)
    assert item.continuation_nudged_at is not None
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == member.id,
                MailMessage.subject.like("Continuation progress check:%"),
            )
        )
    ).scalars().all()
    assert len(messages) == 1


async def _recoverable_escalated_item(db, *, autonomy=True, continuation=True):
    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = autonomy
    scope.continuation_enabled = continuation
    await _create_registered_slot_member(db, slots[0])
    owner = await _create_registered_slot_member(db, slots[1])
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=950,
        issue_title="Recover the preserved attempt",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason="retry_count_exhausted",
        status_note="Hosted playback check failed",
        owner_slot_id=slots[1].id,
        dispatch_nonce="recovery-nonce",
        dispatch_head_ref=f"deck/slot-{slots[1].id}/issue-950-recovery",
        dispatch_base_ref="origin/master",
        pr_number=950,
        approval_round_count=1,
        retry_count=3,
        last_verified_sha="failed-head",
    )
    db.add(item)
    await db.flush()
    workspace = await _lease_for(db, scope, item)
    pane_pid = os.getpid()
    pane_proc_start = read_proc_stat(pane_pid)[1]
    observed_session = MailAgentSession(
        member_id=owner.id,
        provider=slots[1].provider,
        source="observed",
        session_key="tmux:recovery-owner",
        cwd=slots[1].repo_path,
        tmux_target="recovery:1.0",
        pane_id="%91",
        pid=pane_pid,
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
        mailbox_status="observed",
        last_seen_at=datetime.utcnow(),
    )
    authenticated_session = MailAgentSession(
        member_id=owner.id,
        provider=slots[1].provider,
        source="mcp",
        session_key="mcp:recovery-owner",
        cwd=slots[1].repo_path,
        team_preset_id=preset.id,
        team_slot_id=slots[1].id,
        mailbox_status="connected",
        last_seen_at=datetime.utcnow(),
        bound_pane_pid=pane_pid,
        bound_pane_proc_start=pane_proc_start,
        wake_enabled=True,
        capability_token_hash=agent_mail_service.hash_capability_token(
            "recovery-owner-token"
        ),
    )
    db.add_all([observed_session, authenticated_session])
    await db.commit()
    return preset, slots, scope, item, workspace, owner, observed_session


async def _continuation_transport_authority(
    db,
    item,
    workspace,
    owner,
    *,
    status="pending",
):
    _current_owner, leader = await agent_mail_service._dispatch_participants(db, item)
    revision = GithubAttemptScopeRevision(
        work_item_id=item.id,
        dispatch_nonce=item.dispatch_nonce,
        revision=1,
        owner_slot_id=item.owner_slot_id,
        owner_member_id=owner.id,
        phase="implementation",
        execution_target="workspace",
        summary="Apply one bounded recovery fix",
        allowed_paths=["src/fix.py"],
        allowed_actions=["edit_production", "push_pr_head"],
        allowed_commands=["pytest -q"],
        prohibited_actions=[],
        tool_fallbacks={},
        baseline_head_sha="a" * 40,
        baseline_tree_sha="b" * 40,
        originating_escalation_reason=item.escalation_reason,
        expected_workspace_id=workspace.id,
        expected_lease_token_hash=github_approval_service.lease_token_hash(
            workspace.lease_token
        ),
        max_failed_heads=1,
        status={"pending": "proposed", "approved": "approved", "rejected": "rejected"}[
            status
        ],
        approved_at=datetime.utcnow() if status == "approved" else None,
    )
    db.add(revision)
    await db.flush()
    request = GithubApprovalRequest(
        work_item_id=item.id,
        request_kind="continuation",
        dispatch_nonce=item.dispatch_nonce,
        approval_round=item.approval_round_count,
        owner_member_id=owner.id,
        leader_member_id=leader.id,
        scope_revision_id=revision.id,
        request_fingerprint="transport-fixture",
        status=status,
        reason=(
            "Approved bounded recovery"
            if status == "approved"
            else "Revise the recovery proposal"
            if status == "rejected"
            else None
        ),
        decided_at=datetime.utcnow() if status != "pending" else None,
    )
    db.add(request)
    await db.flush()
    revision.approval_request_id = request.id
    await db.commit()
    return request, revision, leader


async def _send_continuation_request_root(db, item, request, revision):
    return await agent_mail_service.send_message(
        db,
        MailMessageCreate(
            kind="context_request",
            sender_member_id=request.owner_member_id,
            recipient_member_id=request.leader_member_id,
            subject=(
                f"Continuation revision {revision.revision} for work item {item.id}"
            ),
            body_markdown=revision.summary,
            payload=github_approval_service.continuation_request_payload(
                request,
                revision,
            ),
        ),
        authenticated_sender_member_id=request.owner_member_id,
        delivery_key=f"github-approval:{request.id}:request",
        auto_nudge=False,
    )


async def _send_continuation_decision(db, request, revision):
    return await agent_mail_service.send_authoritative_decision(
        db,
        MailMessageCreate(
            kind="answer",
            sender_member_id=request.leader_member_id,
            thread_root_id=request.request_message_id,
            body_markdown=request.reason,
            payload=github_approval_service.continuation_decision_payload(
                request,
                revision,
            ),
            decision=request.status,
        ),
        authenticated_sender_member_id=request.leader_member_id,
        approval_round=request.approval_round,
        delivery_key=f"github-approval:{request.id}:decision",
    )


def _assert_actionable_owner_ack_nudge(
    nudges,
    *,
    owner,
    item,
    revision,
    workspace,
):
    assert len(nudges) == 1
    member_ids, kwargs = nudges[0]
    assert member_ids == {owner.id}
    assert kwargs["bypass_cooldown"] is True
    prompt = kwargs["nudge_prompt"]
    assert f"work item {item.id}" in prompt
    assert f"revision {revision.revision}" in prompt
    assert f"message {revision.delivery_message_id}" in prompt
    assert "`synth_city_check_inbox(unread_only=False)`" in prompt
    assert "`synth_city_ack_continuation`" in prompt
    assert "Do not execute" in prompt
    assert workspace.lease_token not in prompt


async def _create_replacement_slot_member(db, slot):
    member = MailTeamMember(
        identity_key=f"slot:replacement:{slot.id}",
        repo_id=slot.repo_id,
        repo_path=slot.repo_path,
        repo_name=slot.repo_name,
        display_name=f"Replacement {slot.display_name}",
        participant_kind="team_slot",
        team_preset_id=slot.preset_id,
        team_slot_id=slot.id,
        role=slot.role,
        charter=slot.charter,
    )
    db.add(member)
    await db.commit()
    return member


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_requires_one_pane_and_fresh_authenticated_mcp():
    invalid_session_evidence_rows = (
        'missing_mcp',
        'unauthenticated_mcp',
        'offline_mcp',
        'stale_mcp',
        'hook_only',
        'duplicate_observed',
    )
    for invalid_session_evidence in invalid_session_evidence_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_requires_one_pane_and_fresh_authenticated_mcp(db, monkeypatch, invalid_session_evidence)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {invalid_session_evidence=}")
            raise


async def _check_recovery_monitor_requires_one_pane_and_fresh_authenticated_mcp(db, monkeypatch, invalid_session_evidence):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, scope, item, _workspace, owner, observed_session = (
        await _recoverable_escalated_item(db)
    )
    authenticated_session = (
        await db.execute(
            select(MailAgentSession).where(
                MailAgentSession.member_id == owner.id,
                MailAgentSession.source == "mcp",
            )
        )
    ).scalar_one()
    if invalid_session_evidence == "missing_mcp":
        await db.delete(authenticated_session)
    elif invalid_session_evidence == "unauthenticated_mcp":
        authenticated_session.capability_token_hash = None
    elif invalid_session_evidence == "offline_mcp":
        authenticated_session.mailbox_status = "offline"
    elif invalid_session_evidence == "stale_mcp":
        authenticated_session.last_seen_at = datetime.utcnow() - timedelta(hours=2)
    elif invalid_session_evidence == "hook_only":
        authenticated_session.source = "hook"
        authenticated_session.session_key = "hook:recovery-owner"
    else:
        db.add(
            MailAgentSession(
                member_id=owner.id,
                provider=slots[1].provider,
                source="observed",
                session_key="tmux:recovery-owner-duplicate",
                cwd=slots[1].repo_path,
                tmux_target="recovery:1.1",
                team_preset_id=scope.preset_id,
                team_slot_id=slots[1].id,
                mailbox_status="observed",
                last_seen_at=datetime.utcnow(),
            )
        )
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        get_pull,
    )

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    await db.refresh(observed_session)
    assert item.continuation_nudged_at is None
    assert (
        await db.execute(
            select(MailMessage).where(
                MailMessage.subject.like("Recovery proposal requested:%")
            )
        )
    ).scalars().all() == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_continuation_authority_suppresses_release_reminder():
    authority_status_rows = ('pending', 'approved', 'active')
    for authority_status in authority_status_rows:
        try:
            async with _database() as db:
                await _check_continuation_authority_suppresses_release_reminder(db, authority_status)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {authority_status=}")
            raise


async def _check_continuation_authority_suppresses_release_reminder(db, authority_status):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request_status = (
        "approved" if authority_status in {"approved", "active"} else "pending"
    )
    _request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status=request_status,
    )
    if authority_status == "active":
        revision.status = "active"
        item.dispatch_status = "dispatched"
        await db.commit()

    assert await github_dispatch_service.remind_held_leases(db, scope) == 0

    await db.refresh(workspace)
    assert workspace.lease_release_reminded_at is None
    release_messages = (
        await db.execute(
            select(MailMessage).where(MailMessage.subject.like("Release needed:%"))
        )
    ).scalars().all()
    assert release_messages == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_sends_one_idempotent_owner_proposal_instruction():
    reason_rows = ('retry_count_exhausted', 'continuation_revision_exhausted')
    for reason in reason_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_sends_one_idempotent_owner_proposal_instruction(db, monkeypatch, reason)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {reason=}")
            raise


async def _check_recovery_monitor_sends_one_idempotent_owner_proposal_instruction(db, monkeypatch, reason):
    _isolate_agent_mail_nudges(monkeypatch)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 0)
    monkeypatch.setattr(
        settings,
        "github_recovery_nudge_cooldown_seconds",
        3600,
    )
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    item.escalation_reason = reason
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr("app.services.github_dispatch_service.github_client.get_pull", get_pull)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    first_nudge = item.continuation_nudged_at
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    await db.refresh(workspace)
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == owner.id,
                MailMessage.subject.like("Recovery proposal requested:%"),
            )
        )
    ).scalars().all()
    assert len(messages) == 1
    assert item.continuation_nudged_at == first_nudge
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == reason
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "t1"
    assert await github_approval_service.current_pending(db, item.id) is None
    assert "Perform read-only diagnosis first" in messages[0].body_markdown
    assert "synth_city_request_continuation" in messages[0].body_markdown
    assert len(nudges) == 1
    member_ids, nudge_options = nudges[0]
    assert member_ids == {owner.id}
    assert nudge_options["bypass_cooldown"] is True
    nudge_prompt = nudge_options["nudge_prompt"]
    assert "synth_city_check_inbox(unread_only=False)" in nudge_prompt
    assert f"work item {item.id}" in nudge_prompt
    assert f"issue #{item.issue_number}" in nudge_prompt
    assert "read-only diagnosis" in nudge_prompt
    assert "synth_city_request_continuation" in nudge_prompt
    assert "diagnostic" in nudge_prompt
    assert "revert_diagnostic_changes" in nudge_prompt
    assert "implementation" in nudge_prompt
    assert "push_pr_head" in nudge_prompt
    assert "request_verification" in nudge_prompt
    assert "diagnostic" in messages[0].body_markdown
    assert "revert_diagnostic_changes" in messages[0].body_markdown
    assert "implementation" in messages[0].body_markdown
    assert "push_pr_head" in messages[0].body_markdown
    assert "request_verification" in messages[0].body_markdown
    for prohibited_action in ("edit", "build", "push", "release", "retry"):
        assert prohibited_action in nudge_prompt.lower()
    assert messages[0].payload["failure_evidence"] == {
        "escalation_reason": reason,
        "status_note": "Hosted playback check failed",
        "retry_count": 3,
        "diagnostic_retry_count": 0,
        "last_verified_sha": "failed-head",
        "diagnostic_last_verified_sha": None,
    }
    assert "t1" not in str(messages[0].payload)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_reproposes_after_revision_budget_exhaustion(
    db,
    monkeypatch,
):
    _isolate_agent_mail_nudges(monkeypatch)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 0)
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="rejected",
    )
    request.status = "expired"
    revision.status = "exhausted"
    revision.failed_head_count = 1
    revision.last_failed_head_sha = "failed-revision-head"
    item.active_scope_revision = revision.revision
    item.escalation_reason = "continuation_budget_exhausted"
    await db.commit()

    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)
    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        get_pull,
    )

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    await db.refresh(workspace)
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key.startswith(
                    f"github-recovery:{item.id}:{item.dispatch_nonce}:proposal:2:escalation:"
                )
            )
        )
    ).scalars().all()
    assert len(messages) == 1
    assert item.dispatch_status == "escalated"
    assert item.active_scope_revision == revision.revision
    assert item.escalation_reason == "continuation_revision_exhausted"
    assert workspace.leased_item_id == item.id
    assert len(nudges) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_does_not_reclassify_true_or_diagnostic_budget_exhaustion():
    rows = (('diagnostic', 2), ('implementation', 1))
    for phase, revision_limit in rows:
        try:
            async with _database() as db:
                await _check_recovery_monitor_does_not_reclassify_true_or_diagnostic_budget_exhaustion(db, phase, revision_limit)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {phase=}, {revision_limit=}")
            raise


async def _check_recovery_monitor_does_not_reclassify_true_or_diagnostic_budget_exhaustion(db, phase, revision_limit):
    _preset, _slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="rejected",
    )
    request.status = "expired"
    revision.phase = phase
    revision.status = "exhausted"
    revision.failed_head_count = revision.max_failed_heads
    item.active_scope_revision = revision.revision
    item.attempt_phase = phase
    item.escalation_reason = "continuation_budget_exhausted"
    scope.max_continuation_revisions = revision_limit
    await db.commit()

    await github_dispatch_service.monitor_recovery(db, scope, _slots)

    await db.refresh(item)
    assert item.escalation_reason == "continuation_budget_exhausted"
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == owner.id,
                MailMessage.subject.like("Recovery proposal requested:%"),
            )
        )
    ).scalars().all()
    assert messages == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_distinguishes_escalations_without_a_new_revision(
    db, monkeypatch
):
    _isolate_agent_mail_nudges(monkeypatch)
    monkeypatch.setattr(settings, "github_recovery_nudge_cooldown_seconds", 0)
    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        AsyncMock(return_value={"state": "open", "merged_at": None}),
    )
    _preset, slots, scope, item, _workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    item.dispatch_status = "verifying"
    item.continuation_nudged_at = None
    await github_dispatch_service.escalate_without_notification(
        db, item, "continuation_revision_exhausted", "A later failure needs recovery"
    )
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    item.status_note = "The same escalation received a progress update"
    await db.commit()
    await github_dispatch_service.monitor_recovery(db, scope, slots)
    messages = (
        await db.scalars(
            select(MailMessage)
            .where(
                MailMessage.recipient_member_id == owner.id,
                MailMessage.subject.like("Recovery proposal requested:%"),
            )
            .order_by(MailMessage.id)
        )
    ).all()
    assert len(messages) == 2
    assert messages[0].delivery_key != messages[1].delivery_key
    assert [
        message.payload["failure_evidence"]["status_note"] for message in messages
    ] == ["Hosted playback check failed", "A later failure needs recovery"]
    assert await github_approval_service.continuation_budget_usage(
        db, item.id, item.dispatch_nonce
    ) == (0, 0)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_proposal_failure_rolls_back_only_the_failed_delivery(
    db, monkeypatch, caplog
):
    _isolate_agent_mail_nudges(monkeypatch)
    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        AsyncMock(return_value={"state": "open", "merged_at": None}),
    )
    _preset, slots, scope, failed, _workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    healthy = GithubWorkItem(
        scope_id=scope.id,
        issue_number=951,
        issue_title="Another recoverable attempt",
        issue_url="https://example.test/951",
        github_updated_at=datetime.utcnow(),
        dispatch_status="escalated",
        escalation_reason=failed.escalation_reason,
        owner_slot_id=failed.owner_slot_id,
        dispatch_nonce="other-recovery-nonce",
        pr_number=951,
    )
    db.add(healthy)
    await db.flush()
    await _lease_for(db, scope, healthy)
    failed_id, healthy_id = failed.id, healthy.id
    real_send = agent_mail_service.send_message

    async def fail_one_delivery(session, request, **kwargs):
        response = await real_send(session, request, **kwargs)
        if request.payload["work_item_id"] == failed_id:
            raise MailDeliveryIntegrityError("synthetic delivery conflict")
        return response

    monkeypatch.setattr(agent_mail_service, "send_message", fail_one_delivery)
    caplog.set_level(logging.DEBUG, logger=dispatch_module.__name__)
    failed.status_note = "A poll write to preserve"
    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await db.commit()
    await db.refresh(failed)
    await db.refresh(healthy)

    messages = (
        await db.scalars(select(MailMessage).where(
            MailMessage.recipient_member_id == owner.id,
            MailMessage.subject.like("Recovery proposal requested:%"),
        ))
    ).all()
    assert [message.payload["work_item_id"] for message in messages] == [healthy_id]
    assert failed.status_note == "A poll write to preserve"
    assert failed.continuation_nudged_at is None
    assert healthy.continuation_nudged_at is not None
    assert any(
        getattr(record, "work_item_id", None) == failed_id
        and getattr(record, "block_code", None) == "recovery_proposal_delivery_failed"
        for record in caplog.records
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_records_transport_mail_conflict(db, monkeypatch, caplog):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    await _continuation_transport_authority(db, item, workspace, owner)
    monkeypatch.setattr(
        github_approval_service,
        "repair_continuation_transport",
        AsyncMock(side_effect=MailDeliveryIntegrityError("synthetic delivery conflict")),
    )
    caplog.set_level(logging.DEBUG, logger=dispatch_module.__name__)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    assert item.dispatch_status == "escalated"
    assert any(
        getattr(record, "work_item_id", None) == item.id
        and getattr(record, "block_code", None) == "recovery_transport_delivery_failed"
        for record in caplog.records
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_uses_a_new_delivery_key_for_each_proposal_cycle(
    db, monkeypatch
):
    _isolate_agent_mail_nudges(monkeypatch)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 0)
    monkeypatch.setattr(
        settings,
        "github_recovery_nudge_cooldown_seconds",
        3600,
    )
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)
    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        get_pull,
    )

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="rejected",
    )
    request.status = "expired"
    revision.status = "superseded"
    item.status_note = "The prior continuation was cancelled safely"
    item.continuation_nudged_at = None
    await db.commit()

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await db.refresh(item)
    item.continuation_nudged_at = None
    await db.commit()
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    messages = (
        await db.execute(
            select(MailMessage)
            .where(
                MailMessage.recipient_member_id == owner.id,
                MailMessage.subject.like("Recovery proposal requested:%"),
            )
            .order_by(MailMessage.id)
        )
    ).scalars().all()
    assert [message.delivery_key for message in messages] == [
        f"github-recovery:{item.id}:{item.dispatch_nonce}:proposal:{number}:escalation:legacy:owner:{owner.id}"
        for number in (1, 2)
    ]
    assert messages[0].payload["failure_evidence"]["status_note"] == (
        "Hosted playback check failed"
    )
    assert messages[1].payload["failure_evidence"]["status_note"] == (
        "The prior continuation was cancelled safely"
    )
    assert len(nudges) == 3
    assert all(member_ids == {owner.id} for member_ids, _options in nudges)
    await db.refresh(item)
    await db.refresh(workspace)
    await db.refresh(revision)
    assert item.dispatch_status == "escalated"
    assert item.pr_number == 950
    assert item.retry_count == 3
    assert item.diagnostic_retry_count == 0
    assert workspace.leased_item_id == item.id
    assert workspace.lease_token == "t1"
    assert revision.status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_replays_actionable_wake_after_post_mail_crash(
    db, monkeypatch
):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, scope, item, _workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr(
        "app.services.github_dispatch_service.github_client.get_pull",
        get_pull,
    )
    nudges = []

    async def crash_then_record(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))
        if len(nudges) == 1:
            raise RuntimeError("crash after durable recovery mail")

    monkeypatch.setattr(
        agent_mail_service,
        "auto_nudge_members",
        crash_then_record,
    )

    with pytest.raises(RuntimeError, match="crash after durable recovery mail"):
        await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    assert item.continuation_nudged_at is None

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.recipient_member_id == owner.id,
                MailMessage.subject.like("Recovery proposal requested:%"),
            )
        )
    ).scalars().all()
    assert len(messages) == 1
    assert item.continuation_nudged_at is not None
    assert len(nudges) == 2
    assert nudges[0] == nudges[1]
    member_ids, nudge_options = nudges[1]
    assert member_ids == {owner.id}
    assert nudge_options["bypass_cooldown"] is True
    assert "synth_city_request_continuation" in nudge_options["nudge_prompt"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_leaves_ineligible_items_without_recovery():
    await _exercise_recovery_monitor_refuses_disabled_offline_or_human_stop_items()
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with _database() as db:
            await _exercise_recovery_monitor_refuses_closed_pr(db, monkeypatch)


async def _exercise_recovery_monitor_refuses_disabled_offline_or_human_stop_items():
    rows = (
        (False, True, False, 'retry_count_exhausted', 950),
        (True, False, False, 'retry_count_exhausted', 950),
        (True, True, True, 'retry_count_exhausted', 950),
        (True, True, False, 'abandoned_by_operator', 950),
        (True, True, False, 'retry_count_exhausted', None),
    )
    for autonomy, continuation, remove_session, reason, pr_number in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_refuses_disabled_offline_or_human_stop_items(db, monkeypatch, autonomy, continuation, remove_session, reason, pr_number)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {autonomy=}, {continuation=}, {remove_session=}, {reason=}, {pr_number=}")
            raise


async def _check_recovery_monitor_refuses_disabled_offline_or_human_stop_items(db, monkeypatch, autonomy, continuation, remove_session, reason, pr_number):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, scope, item, _workspace, _owner, session = (
        await _recoverable_escalated_item(
            db,
            autonomy=autonomy,
            continuation=continuation,
        )
    )
    item.escalation_reason = reason
    item.pr_number = pr_number
    if remove_session:
        await db.delete(session)
    await db.commit()

    async def get_pull(*_args, **_kwargs):
        return {"state": "open", "merged_at": None}

    monkeypatch.setattr("app.services.github_dispatch_service.github_client.get_pull", get_pull)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    assert item.continuation_nudged_at is None
    messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.subject.like("Recovery proposal requested:%")
            )
        )
    ).scalars().all()
    assert messages == []


async def _exercise_recovery_monitor_refuses_closed_pr(db, monkeypatch):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, scope, item, _workspace, _owner, _session = (
        await _recoverable_escalated_item(db)
    )

    async def get_pull(*_args, **_kwargs):
        return {"state": "closed", "merged_at": None}

    monkeypatch.setattr("app.services.github_dispatch_service.github_client.get_pull", get_pull)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    assert item.continuation_nudged_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_repairs_pending_request_transport_once():
    mail_committed_before_link_rows = (False, True)
    for mail_committed_before_link in mail_committed_before_link_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_repairs_pending_request_transport_once(db, monkeypatch, mail_committed_before_link)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {mail_committed_before_link=}")
            raise


async def _check_recovery_monitor_repairs_pending_request_transport_once(db, monkeypatch, mail_committed_before_link):
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 0)
    monkeypatch.setattr(
        settings,
        "github_continuation_leader_nudge_cooldown_seconds",
        3600,
    )
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
    )
    durable_root = None
    if mail_committed_before_link:
        durable_root = await _send_continuation_request_root(
            db,
            item,
            request,
            revision,
        )
    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    roots = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key
                == f"github-approval:{request.id}:request"
            )
        )
    ).scalars().all()
    receipts = (
        await db.execute(
            select(MailReceipt).where(
                MailReceipt.message_id == request.request_message_id
            )
        )
    ).scalars().all()
    assert len(roots) == 1
    assert request.request_message_id == roots[0].id
    if durable_root is not None:
        assert request.request_message_id == durable_root.id
    assert [(receipt.member_id, receipt.read_at) for receipt in receipts] == [
        (leader.id, None)
    ]
    assert revision.delivery_attempt_count == 1
    assert revision.last_delivery_attempt_at is not None
    assert len(nudges) == 1
    member_ids, nudge_options = nudges[0]
    assert member_ids == {leader.id}
    assert nudge_options["bypass_cooldown"] is True
    leader_prompt = nudge_options["nudge_prompt"]
    assert "synth_city_check_inbox(unread_only=False)" in leader_prompt
    assert "synth_city_decide_continuation" in leader_prompt
    assert f"work item {item.id}" in leader_prompt
    assert f"revision {revision.revision}" in leader_prompt
    assert "diagnostic" in leader_prompt
    assert "revert_diagnostic_changes" in leader_prompt
    assert "implementation" in leader_prompt
    assert "push_pr_head" in leader_prompt
    assert "request_verification" in leader_prompt
    assert workspace.lease_token not in leader_prompt


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_logs_structured_redacted_transport_action(
    db,
    monkeypatch,
    caplog,
):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    _request, revision, leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
    )

    async def record_nudge(_db, member_ids, **_kwargs):
        assert set(member_ids) == {leader.id}

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    with caplog.at_level(
        logging.DEBUG,
        logger="app.services.github_dispatch_service",
    ):
        await github_dispatch_service.monitor_recovery(db, scope, slots)

    record = next(
        record
        for record in caplog.records
        if getattr(record, "monitor_name", None) == "monitor_recovery"
    )
    assert record.work_item_id == item.id
    assert record.scope_revision == revision.revision
    assert record.revision_phase == "implementation"
    assert record.revision_status == "proposed"
    assert record.monitor_action == "nudge_leader"
    assert record.block_code is None
    assert record.grace_anchor is not None
    serialized = str(record.__dict__)
    assert workspace.lease_token not in serialized
    assert revision.summary not in serialized
    assert revision.allowed_commands[0] not in serialized


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_concurrent_recovery_monitors_create_one_root_receipt_and_nudge(
    tmp_path,
    monkeypatch,
):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'recovery-race.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as setup_db:
        _preset, _slots, scope, item, workspace, owner, _session = (
            await _recoverable_escalated_item(setup_db)
        )
        request, revision, leader = await _continuation_transport_authority(
            setup_db,
            item,
            workspace,
            owner,
        )
        scope_id = scope.id
        request_id = request.id
        revision_id = revision.id
        leader_id = leader.id

    both_workers_ready = asyncio.Event()
    arrival_lock = asyncio.Lock()
    arrivals = 0

    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    async def run_monitor():
        nonlocal arrivals
        async with arrival_lock:
            arrivals += 1
            if arrivals == 2:
                both_workers_ready.set()
        await both_workers_ready.wait()
        async with maker() as worker_db:
            worker_scope = await worker_db.get(TeamGithubScope, scope_id)
            worker_slots = (
                await worker_db.execute(
                    select(AgentTeamSlot)
                    .where(AgentTeamSlot.preset_id == worker_scope.preset_id)
                    .order_by(AgentTeamSlot.position)
                )
            ).scalars().all()
            await github_dispatch_service.monitor_recovery(
                worker_db,
                worker_scope,
                worker_slots,
            )

    await asyncio.gather(run_monitor(), run_monitor())

    async with maker() as verify_db:
        stored_request = await verify_db.get(GithubApprovalRequest, request_id)
        stored_revision = await verify_db.get(
            GithubAttemptScopeRevision,
            revision_id,
        )
        roots = (
            await verify_db.execute(
                select(MailMessage).where(
                    MailMessage.delivery_key
                    == f"github-approval:{request_id}:request"
                )
            )
        ).scalars().all()
        receipts = (
            await verify_db.execute(
                select(MailReceipt).where(
                    MailReceipt.message_id == stored_request.request_message_id
                )
            )
        ).scalars().all()
        assert len(roots) == 1
        assert len(receipts) == 1
        assert receipts[0].member_id == leader_id
        assert stored_revision.delivery_attempt_count == 1
        assert nudges == [{leader_id}]
    await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_repairs_approved_transport_boundaries_once():
    stage_rows = ('authority', 'decision_mail', 'decision_link', 'delivery_mail')
    for stage in stage_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_repairs_approved_transport_boundaries_once(db, monkeypatch, stage)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {stage=}")
            raise


async def _check_recovery_monitor_repairs_approved_transport_boundaries_once(db, monkeypatch, stage):
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 0)
    monkeypatch.setattr(
        settings,
        "github_continuation_owner_ack_nudge_cooldown_seconds",
        3600,
    )
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    await db.commit()
    durable_decision = None
    durable_delivery = None
    if stage in {"decision_mail", "decision_link", "delivery_mail"}:
        durable_decision = await _send_continuation_decision(db, request, revision)
    if stage in {"decision_link", "delivery_mail"}:
        request.decision_message_id = durable_decision.id
        await db.commit()
    if stage == "delivery_mail":
        durable_delivery = await agent_mail_service.send_direct_message(
            db,
            recipient_member_id=revision.owner_member_id,
            subject=(
                f"Approved continuation revision {revision.revision} for work item "
                f"{item.id}"
            ),
            body_markdown=(
                f"Continuation revision {revision.revision} is approved. "
                "Acknowledge it before making changes.\n\n"
                f"{revision.summary}"
            ),
            payload=github_approval_service.continuation_delivery_payload(
                request,
                revision,
            ),
            auto_nudge=False,
            delivery_key=f"github-scope:{revision.id}:delivery",
        )
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    decisions = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key
                == f"github-approval:{request.id}:decision"
            )
        )
    ).scalars().all()
    deliveries = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key
                == f"github-scope:{revision.id}:delivery"
            )
        )
    ).scalars().all()
    assert len(decisions) == 1
    assert len(deliveries) == 1
    assert request.decision_message_id == decisions[0].id
    assert revision.delivery_message_id == deliveries[0].id
    if durable_decision is not None:
        assert request.decision_message_id == durable_decision.id
    if durable_delivery is not None:
        assert revision.delivery_message_id == durable_delivery.id
    assert revision.delivered_at is not None
    assert revision.last_ack_nudge_at is not None
    assert nudges == [{owner.id}]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_transport_freezes_with_autonomy_off_then_resumes_once():
    stage_rows = (
        'proposal_authority',
        'request_mail',
        'decision_authority',
        'decision_mail',
        'delivery_mail',
    )
    for stage in stage_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_transport_freezes_with_autonomy_off_then_resumes_once(db, monkeypatch, stage)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {stage=}")
            raise


async def _check_recovery_transport_freezes_with_autonomy_off_then_resumes_once(db, monkeypatch, stage):
    monkeypatch.setattr(
        settings,
        "github_continuation_leader_nudge_cooldown_seconds",
        3600,
    )
    monkeypatch.setattr(
        settings,
        "github_continuation_owner_ack_nudge_cooldown_seconds",
        3600,
    )
    preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db, autonomy=False)
    )
    approved = stage in {"decision_authority", "decision_mail", "delivery_mail"}
    request, revision, leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved" if approved else "pending",
    )
    if stage != "proposal_authority":
        root = await _send_continuation_request_root(db, item, request, revision)
        if stage != "request_mail":
            request.request_message_id = root.id
            await db.commit()
    if stage in {"decision_mail", "delivery_mail"}:
        decision = await _send_continuation_decision(db, request, revision)
        if stage == "delivery_mail":
            request.decision_message_id = decision.id
            await db.commit()
            await agent_mail_service.send_direct_message(
                db,
                recipient_member_id=revision.owner_member_id,
                subject=(
                    f"Approved continuation revision {revision.revision} for work item "
                    f"{item.id}"
                ),
                body_markdown=(
                    f"Continuation revision {revision.revision} is approved. "
                    "Acknowledge it before making changes.\n\n"
                    f"{revision.summary}"
                ),
                payload=github_approval_service.continuation_delivery_payload(
                    request,
                    revision,
                ),
                auto_nudge=False,
                delivery_key=f"github-scope:{revision.id}:delivery",
            )
    before = {
        "request_message_id": request.request_message_id,
        "decision_message_id": request.decision_message_id,
        "delivery_message_id": revision.delivery_message_id,
        "delivery_attempt_count": revision.delivery_attempt_count,
        "last_delivery_attempt_at": revision.last_delivery_attempt_at,
        "last_ack_nudge_at": revision.last_ack_nudge_at,
        "mail_count": await db.scalar(select(func.count()).select_from(MailMessage)),
        "receipt_count": await db.scalar(select(func.count()).select_from(MailReceipt)),
    }
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    after_disabled = {
        "request_message_id": request.request_message_id,
        "decision_message_id": request.decision_message_id,
        "delivery_message_id": revision.delivery_message_id,
        "delivery_attempt_count": revision.delivery_attempt_count,
        "last_delivery_attempt_at": revision.last_delivery_attempt_at,
        "last_ack_nudge_at": revision.last_ack_nudge_at,
        "mail_count": await db.scalar(select(func.count()).select_from(MailMessage)),
        "receipt_count": await db.scalar(select(func.count()).select_from(MailReceipt)),
    }
    assert after_disabled == before
    assert nudges == []

    preset.autonomy_enabled = True
    await db.commit()
    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    roots = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key == f"github-approval:{request.id}:request"
            )
        )
    ).scalars().all()
    decisions = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key == f"github-approval:{request.id}:decision"
            )
        )
    ).scalars().all()
    deliveries = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key == f"github-scope:{revision.id}:delivery"
            )
        )
    ).scalars().all()
    assert len(roots) == 1
    assert request.request_message_id == roots[0].id
    if approved:
        assert len(decisions) == 1
        assert len(deliveries) == 1
        assert request.decision_message_id == decisions[0].id
        assert revision.delivery_message_id == deliveries[0].id
        assert nudges == [{owner.id}]
    else:
        assert decisions == []
        assert deliveries == []
        assert nudges == [{leader.id}]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_repairs_rejected_decision_without_owner_delivery(
    db,
    monkeypatch,
):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="rejected",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    assert request.decision_message_id is not None
    assert revision.delivery_message_id is None
    assert revision.status == "rejected"
    assert nudges == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_approved_continuation_delivery_wake_is_actionable_and_secret_free(
    db,
    monkeypatch,
):
    _preset, _slots, _scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    decision = await _send_continuation_decision(db, request, revision)
    request.decision_message_id = decision.id
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    delivered_revision, delivered = (
        await github_approval_service.deliver_approved_continuation(
            db,
            item,
            request,
            revision,
        )
    )

    assert delivered is True
    assert delivered_revision.delivery_message_id is not None
    _assert_actionable_owner_ack_nudge(
        nudges,
        owner=owner,
        item=item,
        revision=delivered_revision,
        workspace=workspace,
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_nudges_only_current_owner_after_delivery_cooldown(
    db,
    monkeypatch,
):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    await db.commit()
    decision = await _send_continuation_decision(db, request, revision)
    request.decision_message_id = decision.id
    await db.commit()
    await github_approval_service.deliver_approved_continuation(
        db,
        item,
        request,
        revision,
    )
    revision.last_ack_nudge_at = datetime.utcnow() - timedelta(minutes=10)
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **kwargs):
        nudges.append((set(member_ids), kwargs))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    _assert_actionable_owner_ack_nudge(
        nudges,
        owner=owner,
        item=item,
        revision=revision,
        workspace=workspace,
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_read_continuation_delivery_remains_wakeable_until_owner_ack(
    db, monkeypatch
):
    _isolate_agent_mail_nudges(monkeypatch)
    _preset, slots, _scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db, item, workspace, owner, status="approved"
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    await db.commit()
    decision = await _send_continuation_decision(db, request, revision)
    request.decision_message_id = decision.id
    await db.commit()
    await github_approval_service.deliver_approved_continuation(
        db, item, request, revision
    )
    assert revision.delivery_message_id is not None
    await db.execute(
        update(MailReceipt)
        .where(MailReceipt.member_id == owner.id)
        .values(read_at=datetime.utcnow())
    )
    revision.last_ack_nudge_at = datetime.utcnow() - timedelta(minutes=10)
    await db.commit()
    assert await agent_mail_service.counts_for_member(db, owner.id) == (0, 0)

    delivered = []

    def record_delivery(session, prompt):
        delivered.append((session.id, prompt))
        return {"target": session.tmux_target, "prompt": prompt}

    monkeypatch.setattr(agent_mail_service, "_send_tmux_inbox_check", record_delivery)
    assert await github_approval_service.nudge_approved_continuation_owner(
        db, revision, cooldown=timedelta(minutes=3)
    ) is True
    assert len(delivered) == 1
    assert "`synth_city_ack_continuation`" in delivered[0][1]
    attempts = (
        await db.execute(
            select(MailWakeAttempt).where(
                MailWakeAttempt.member_id == owner.id,
                MailWakeAttempt.reason_code == "continuation_owner_ack",
            )
        )
    ).scalars().all()
    assert len(attempts) == 1
    assert (attempts[0].unread_count, attempts[0].pending_count) == (0, 0)
    assert attempts[0].result == "delivered"

    revision.acknowledged_at = datetime.utcnow()
    await db.commit()
    assert await agent_mail_service.auto_nudge_members(
        db, {owner.id}, bypass_cooldown=True
    ) == []
    assert len(delivered) == 1

    revision.acknowledged_at = None
    item.owner_slot_id = slots[0].id
    await db.commit()
    assert await agent_mail_service.auto_nudge_members(
        db, {owner.id}, bypass_cooldown=True
    ) == []
    assert len(delivered) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_approved_delivery_wake_failure_repairs_without_duplicate_mail(
    db,
    monkeypatch,
):
    _preset, _slots, _scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    decision = await _send_continuation_decision(db, request, revision)
    request.decision_message_id = decision.id
    await db.commit()
    failed_nudges = []

    async def fail_after_delivery(_db, member_ids, **kwargs):
        failed_nudges.append((set(member_ids), kwargs))
        raise RuntimeError("simulated wake failure")

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", fail_after_delivery)

    with pytest.raises(RuntimeError, match="simulated wake failure"):
        await github_approval_service.deliver_approved_continuation(
            db,
            item,
            request,
            revision,
        )

    await db.refresh(revision)
    durable_delivery_id = revision.delivery_message_id
    assert durable_delivery_id is not None
    _assert_actionable_owner_ack_nudge(
        failed_nudges,
        owner=owner,
        item=item,
        revision=revision,
        workspace=workspace,
    )
    revision.last_ack_nudge_at = datetime.utcnow() - timedelta(minutes=10)
    await db.commit()
    repaired_nudges = []

    async def record_repair_nudge(_db, member_ids, **kwargs):
        repaired_nudges.append((set(member_ids), kwargs))

    monkeypatch.setattr(
        agent_mail_service,
        "auto_nudge_members",
        record_repair_nudge,
    )

    action = await github_approval_service.repair_continuation_transport(
        db,
        item,
        request,
        revision,
        leader_nudge_cooldown=timedelta(hours=1),
        owner_ack_nudge_cooldown=timedelta(minutes=3),
    )

    deliveries = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key == f"github-scope:{revision.id}:delivery"
            )
        )
    ).scalars().all()
    assert action == "nudge_owner_ack"
    assert [message.id for message in deliveries] == [durable_delivery_id]
    _assert_actionable_owner_ack_nudge(
        repaired_nudges,
        owner=owner,
        item=item,
        revision=revision,
        workspace=workspace,
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_supersedes_stale_transport_without_delivery():
    status_rows = ('pending', 'approved', 'rejected')
    drift_rows = ('nonce', 'owner', 'leader')
    for status in status_rows:
        for drift in drift_rows:
            try:
                with pytest.MonkeyPatch.context() as monkeypatch:
                    async with _database() as db:
                        await _check_recovery_monitor_supersedes_stale_transport_without_delivery(db, monkeypatch, status, drift)
            except (Exception, pytest.fail.Exception) as error:
                error.add_note(f"Case parameters {status=}, {drift=}")
                raise


async def _check_recovery_monitor_supersedes_stale_transport_without_delivery(db, monkeypatch, status, drift):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status=status,
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    if drift == "nonce":
        item.dispatch_nonce = "replacement-nonce"
    elif drift == "owner":
        await _create_replacement_slot_member(db, slots[1])
    else:
        await _create_replacement_slot_member(db, slots[0])
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(request)
    await db.refresh(revision)
    root = await db.get(MailMessage, root.id)
    assert request.status == "superseded"
    assert revision.status == "superseded"
    assert root.request_status == "superseded"
    assert request.decision_message_id is None
    assert revision.delivery_message_id is None
    assert nudges == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_expires_pending_authority_and_mail_atomically(
    db,
    monkeypatch,
):
    preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db, autonomy=False)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    revision.expires_at = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await db.refresh(request)
    await db.refresh(revision)
    root_row = await db.get(MailMessage, root.id)
    assert request.status == "pending"
    assert revision.status == "proposed"
    assert root_row.request_status == "pending"
    assert revision.last_delivery_attempt_at is None

    preset.autonomy_enabled = True
    await db.commit()
    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_recovery(db, scope, slots),
                                True, request, revision)

    await db.refresh(request)
    await db.refresh(revision)
    await db.refresh(root_row)
    assert request.status == "expired"
    assert revision.status == "expired"
    assert root_row.request_status == "superseded"
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert nudges == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "approved"])
async def test_recovery_expiry_waits_if_gap_arrives_inside_transport(db, monkeypatch, status):
    from app.services import host_time_away as away
    from tests.test_host_time_away import advance_checks, HOUR

    _preset, slots, scope, item, workspace, owner, _session = await _recoverable_escalated_item(db)
    request, revision, _leader = await _continuation_transport_authority(db, item, workspace, owner, status=status)
    request.request_message_id = (await _send_continuation_request_root(db, item, request, revision)).id
    revision.expires_at = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    host, controller = await _timer_clock(db)
    monkeypatch.setattr(away, "time_away", controller)
    refresh, ensure = db.refresh, github_approval_service.ensure_continuation_decision_message
    interrupted = False

    async def gap_after_refresh(row, *args, **kwargs):
        nonlocal interrupted
        await refresh(row, *args, **kwargs)
        if row is revision and not interrupted:
            interrupted = True
            host.sleep(13 * HOUR)

    async def gap_after_decision(*args, **kwargs):
        nonlocal interrupted
        result = await ensure(*args, **kwargs)
        if not interrupted:
            interrupted = True
            host.sleep(13 * HOUR)
        return result

    if status == "pending":
        monkeypatch.setattr(db, "refresh", gap_after_refresh)
    else:
        monkeypatch.setattr(github_approval_service, "ensure_continuation_decision_message", gap_after_decision)
    await github_dispatch_service.monitor_recovery(db, scope, slots)
    assert interrupted
    await db.refresh(revision)
    await db.refresh(request)
    assert (request.status, revision.status) == (status, "proposed" if status == "pending" else "approved")
    assert workspace.leased_item_id == item.id
    await db.commit()
    await controller.check()
    await advance_checks(controller, host, 900)
    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await db.refresh(revision)
    assert revision.status == "expired"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_expires_approved_unacked_revision_without_delivery(
    db,
    monkeypatch,
):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    root = await _send_continuation_request_root(db, item, request, revision)
    request.request_message_id = root.id
    revision.expires_at = datetime.utcnow() - timedelta(seconds=1)
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_recovery(db, scope, slots),
                                True, request, revision)

    await db.refresh(request)
    await db.refresh(revision)
    assert request.status == "approved"
    assert request.decision_message_id is not None
    assert revision.status == "expired"
    assert revision.delivery_message_id is None
    assert revision.acknowledged_at is None
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "retry_count_exhausted"
    assert nudges == []
    decisions = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.delivery_key
                == f"github-approval:{request.id}:decision"
            )
        )
    ).scalars().all()
    assert len(decisions) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pending_expiry_never_changes_active_revision(db):
    _preset, _slots, _scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="approved",
    )
    revision.status = "active"
    revision.acknowledged_at = datetime.utcnow()
    revision.expires_at = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    result = await github_approval_service.expire_continuation_if_needed(
        db,
        request,
        revision,
    )

    await db.refresh(request)
    await db.refresh(revision)
    assert result is None
    assert request.status == "approved"
    assert revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recovery_monitor_hard_stops_exhausted_attempt_budget():
    budget_rows = ('revisions', 'failed_heads')
    for budget in budget_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_recovery_monitor_hard_stops_exhausted_attempt_budget(db, monkeypatch, budget)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {budget=}")
            raise


async def _check_recovery_monitor_hard_stops_exhausted_attempt_budget(db, monkeypatch, budget):
    _preset, slots, scope, item, workspace, owner, _session = (
        await _recoverable_escalated_item(db)
    )
    request, revision, _leader = await _continuation_transport_authority(
        db,
        item,
        workspace,
        owner,
        status="rejected",
    )
    request.status = "expired"
    revision.status = "expired"
    if budget == "revisions":
        scope.max_continuation_revisions = 1
        scope.max_continuation_failed_heads = 8
    else:
        scope.max_continuation_revisions = 6
        scope.max_continuation_failed_heads = 2
        revision.failed_head_count = 2
        revision.last_failed_head_sha = "failed-head-2"
    await db.commit()
    nudges = []

    async def record_nudge(_db, member_ids, **_kwargs):
        nudges.append(set(member_ids))

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", record_nudge)

    await github_dispatch_service.monitor_recovery(db, scope, slots)
    await github_dispatch_service.monitor_recovery(db, scope, slots)

    await db.refresh(item)
    broadcasts = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.kind == "broadcast",
                MailMessage.subject
                == "Autonomy escalation: continuation_budget_exhausted",
            )
        )
    ).scalars().all()
    recovery_messages = (
        await db.execute(
            select(MailMessage).where(
                MailMessage.subject.like("Recovery proposal requested:%")
            )
        )
    ).scalars().all()
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "continuation_budget_exhausted"
    assert len(broadcasts) == 1
    assert recovery_messages == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_delivery_proven_by_report_not_only_receipt(db, monkeypatch):
    _isolate_agent_mail_nudges(monkeypatch)
    preset, slots, scope = await _team(db)
    stale = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_registration_grace_seconds + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=90,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=slots[1].id,
        dispatched_at=stale,
        updated_at=datetime.utcnow(),
        ack_received_at=datetime.utcnow(),
        brief_delivery_nudge_count=settings.github_brief_delivery_max_nudges,
        brief_delivery_nudge_at=stale,
    )
    db.add(item)
    await db.commit()
    member = await agent_mail_service.get_or_create_slot_member(db, slots[1])
    message = await agent_mail_service.send_direct_message(
        db,
        recipient_member_id=member.id,
        subject="brief",
        body_markdown="b",
        auto_nudge=False,
    )
    item.brief_message_id = message.id
    await _lease_for(
        db,
        scope,
        item,
        lease_last_owner_contact_at=datetime.utcnow(),
    )

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={slots[0].id: "wakeable", slots[1].id: "wakeable"},
    )

    await db.refresh(item)
    assert item.escalation_reason != "brief_unread"
    assert item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param(((None, 185, True), (60, 90, True)), id="escalated"),
    pytest.param(((None, 90, False),), id="waiting"),
])
async def test_brief_unread_escalates_after_delivery_retries_exhausted(rows):
    for team_grace, age, escalated in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_brief_unread_escalates_after_delivery_retries_exhausted(db, monkeypatch, team_grace, age, escalated)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_grace=}, {age=}, {escalated=}")
            raise


async def _check_brief_unread_escalates_after_delivery_retries_exhausted(db, monkeypatch, team_grace, age, escalated):
    _isolate_agent_mail_nudges(monkeypatch)
    preset, slots, scope = await _team(db)
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 180)
    preset.github_nudge_grace_seconds = team_grace
    stale = datetime.utcnow() - timedelta(
        seconds=max(
            settings.github_owner_registration_grace_seconds,
            settings.github_nudge_grace_seconds,
        )
        + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=91,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=slots[1].id,
        dispatched_at=stale,
        updated_at=stale,
        brief_delivery_nudge_count=settings.github_brief_delivery_max_nudges,
        brief_delivery_nudge_at=datetime.utcnow() - timedelta(seconds=age),
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item)

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={slots[0].id: "wakeable", slots[1].id: "wakeable"}), escalated)

    await db.refresh(item)
    assert item.dispatch_status == ("escalated" if escalated else "dispatched")
    assert item.escalation_reason == ("brief_unread" if escalated else None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_brief_unread_is_not_masked_by_leader_ack_timeout(db, monkeypatch):
    _isolate_agent_mail_nudges(monkeypatch)
    preset, slots, scope = await _team(db)
    stale = datetime.utcnow() - timedelta(
        seconds=max(
            settings.github_owner_registration_grace_seconds,
            settings.github_leader_ack_timeout_seconds,
            settings.github_nudge_grace_seconds,
        )
        + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=92,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=slots[1].id,
        dispatched_at=stale,
        updated_at=stale,
        ack_received_at=None,
        last_nudge_at=stale,
        brief_delivery_nudge_count=settings.github_brief_delivery_max_nudges,
        brief_delivery_nudge_at=stale,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item)

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={slots[0].id: "wakeable", slots[1].id: "wakeable"},
    )

    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "brief_unread"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_delivery_and_ack_nudge_counters_are_independent(db, monkeypatch):
    _isolate_agent_mail_nudges(monkeypatch)
    preset, slots, scope = await _team(db)
    leader, owner = slots
    await agent_mail_service.get_or_create_slot_member(db, leader)
    owner_member = await agent_mail_service.get_or_create_slot_member(db, owner)
    stale = datetime.utcnow() - timedelta(
        seconds=max(
            settings.github_owner_registration_grace_seconds,
            settings.github_leader_ack_timeout_seconds,
        )
        + 1
    )
    unread_item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=93,
        issue_title="unread",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=owner.id,
        dispatched_at=stale,
        updated_at=stale,
    )
    delivered_item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=94,
        issue_title="delivered",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=owner.id,
        dispatched_at=stale,
        updated_at=stale,
    )
    db.add_all([unread_item, delivered_item])
    await db.commit()
    unread_message = await agent_mail_service.send_direct_message(
        db,
        recipient_member_id=owner_member.id,
        subject="brief",
        body_markdown="b",
        auto_nudge=False,
    )
    unread_item.brief_message_id = unread_message.id
    await _lease_for(db, scope, unread_item)
    await _lease_for(
        db,
        scope,
        delivered_item,
        lease_last_owner_contact_at=datetime.utcnow(),
    )
    await _pending_initial_plan(db, delivered_item, slots, stale)

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={leader.id: "wakeable", owner.id: "wakeable"},
    )

    await db.refresh(unread_item)
    await db.refresh(delivered_item)
    assert unread_item.brief_delivery_nudge_count == 1
    assert unread_item.last_nudge_at is None
    assert delivered_item.last_nudge_at is not None
    assert delivered_item.brief_delivery_nudge_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_brief_read_after_first_nudge_does_not_escalate(db, monkeypatch):
    _isolate_agent_mail_nudges(monkeypatch)
    preset, slots, scope = await _team(db)
    stale = datetime.utcnow() - timedelta(
        seconds=max(
            settings.github_owner_registration_grace_seconds,
            settings.github_nudge_grace_seconds,
        )
        + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=95,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=stale,
        owner_slot_id=slots[1].id,
        dispatched_at=stale,
        updated_at=datetime.utcnow(),
        ack_received_at=datetime.utcnow(),
        brief_delivery_nudge_count=settings.github_brief_delivery_max_nudges,
        brief_delivery_nudge_at=stale,
    )
    db.add(item)
    await db.commit()
    member = await agent_mail_service.get_or_create_slot_member(db, slots[1])
    message = await agent_mail_service.send_direct_message(
        db,
        recipient_member_id=member.id,
        subject="brief",
        body_markdown="b",
        auto_nudge=False,
    )
    item.brief_message_id = message.id
    receipt = (
        await db.execute(
            select(MailReceipt).where(
                MailReceipt.message_id == message.id,
                MailReceipt.member_id == member.id,
            )
        )
    ).scalar_one()
    receipt.read_at = datetime.utcnow()
    await _lease_for(db, scope, item)

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={slots[0].id: "wakeable", slots[1].id: "wakeable"},
    )

    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.escalation_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("brief_stored", [True, False])
async def test_monitor_escalates_when_leader_offline(db, brief_stored):
    preset, slots, scope = await _team(db)
    architect = slots[0]
    past_registration_grace = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_registration_grace_seconds + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=50,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=past_registration_grace if brief_stored else None,
        owner_slot_id=slots[1].id,
        routing_method="label",
        dispatched_at=past_registration_grace,
        updated_at=past_registration_grace,
    )
    db.add(item)
    await db.commit()

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "offline", slots[1].id: "wakeable"}))
    await db.refresh(item)
    assert item.dispatch_status == ("escalated" if brief_stored else "dispatched")
    assert item.escalation_reason == ("leader_offline" if brief_stored else None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leader_offline_waits_for_known_team_after_unreadable_id(db, monkeypatch, tmp_path):
    from app.models.database import HostGapTeam
    from app.services import host_time_away as away
    from tests.test_host_time_away import answer, advance_checks, HOUR

    preset, slots, scope = await _team(db)
    for slot in slots:
        db.add(MailTeamMember(identity_key=f"gap:{slot.id}", repo_id=slot.repo_id, repo_path=slot.repo_path,
                              repo_name=slot.repo_name, display_name=slot.display_name,
                              team_preset_id=preset.id, team_slot_id=slot.id))
    old = datetime.utcnow() - timedelta(hours=13)
    item = GithubWorkItem(scope_id=scope.id, issue_number=52, issue_title="x", issue_url="u",
                          github_updated_at=old, dispatch_status="dispatched", first_brief_at=old, owner_slot_id=slots[1].id,
                          dispatched_at=old, updated_at=old)
    db.add(item)
    await db.commit()
    workspace = await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    host, _ = await _timer_clock(db)
    maker = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
    host.restart(13 * HOUR)
    controller = away.TimeAway(maker, host)
    await controller.check()

    async def monitor():
        await github_dispatch_service.monitor_dispatched(db, scope, slots, {slots[0].id: "offline", slots[1].id: "wakeable"})
        await db.refresh(item)
        await db.refresh(workspace)
        await db.commit()

    monkeypatch.setattr(away, "time_away", controller)
    await monitor()
    assert item.dispatch_status == "dispatched"
    host.run(30)
    monkeypatch.setattr(away, "BOOT_ID", tmp_path / "missing")
    host.unread = True
    controller = away.TimeAway(maker, host)
    monkeypatch.setattr(away, "time_away", controller)
    await controller.check()
    await monitor()
    assert item.dispatch_status == "dispatched" and workspace.leased_item_id == item.id
    assert (await db.scalar(select(HostGapTeam))).started_at is None
    await db.commit()
    host.unread = False
    await controller.check()
    await monitor()
    assert item.dispatch_status == "dispatched"
    for slot in slots:
        await answer(maker, slot.id, host.now.wall)
    await controller.check()
    await advance_checks(controller, host, 870)
    await monitor()
    assert item.dispatch_status == "dispatched" and workspace.leased_item_id == item.id
    await advance_checks(controller, host, 30)
    await monitor()
    assert item.escalation_reason == "leader_offline" and item.dispatch_status == "escalated"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_young_dispatch_is_not_escalated_for_offline_participant():
    for check in (
        _exercise_monitor_leaves_newly_dispatched_item_when_leader_offline,
        _exercise_monitor_leaves_newly_dispatched_item_when_owner_offline,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_monitor_leaves_newly_dispatched_item_when_leader_offline(db):
    preset, slots, scope = await _team(db)
    architect = slots[0]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=53,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=datetime.utcnow(),
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={architect.id: "offline", slots[1].id: "wakeable"},
    )

    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_escalates_when_owner_offline(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    past_registration_grace = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_registration_grace_seconds + 1
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=51,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=past_registration_grace,
        owner_slot_id=backend.id,
        updated_at=past_registration_grace,
    )
    db.add(item)
    await db.commit()

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "offline"}))

    await db.refresh(item)
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "owner_offline"
    messages = (await db.execute(select(MailMessage))).scalars().all()
    assert any("owner_offline" in (message.subject or "") for message in messages)


async def _exercise_monitor_leaves_newly_dispatched_item_when_owner_offline(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=54,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=datetime.utcnow(),
        owner_slot_id=backend.id,
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={architect.id: "wakeable", backend.id: "offline"},
    )

    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_does_not_escalate_slow_live_owner(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    for wake_state in ("wakeable", "delivered_waiting"):
        item = GithubWorkItem(
            scope_id=scope.id,
            issue_number=60 if wake_state == "wakeable" else 61,
            issue_title="x",
            issue_url="u",
            github_updated_at=datetime.utcnow(),
            dispatch_status="dispatched",
            first_brief_at=datetime.utcnow(),
            owner_slot_id=backend.id,
        )
        db.add(item)
        await db.commit()

        await github_dispatch_service.monitor_dispatched(
            db,
            scope,
            preset_slots=slots,
            wake_state_by_slot={architect.id: "wakeable", backend.id: wake_state},
        )

        await db.refresh(item)
        assert item.dispatch_status == "dispatched"
        assert item.escalation_reason is None


async def _pending_initial_plan(db, item, slots, created_at):
    scope = await db.get(TeamGithubScope, item.scope_id)
    preset = await db.get(AgentTeamPreset, scope.preset_id)
    preset.autonomy_enabled = True
    scope.enabled = True
    members = [await agent_mail_service.get_or_create_slot_member(db, slot) for slot in slots]
    item.dispatch_nonce = "timeout-attempt"
    item.approval_round_count = 1
    await db.flush()
    request = GithubApprovalRequest(
        work_item_id=item.id,
        request_kind="initial_plan",
        dispatch_nonce=item.dispatch_nonce,
        approval_round=item.approval_round_count,
        owner_member_id=members[1].id,
        leader_member_id=members[0].id,
        request_fingerprint="timeout-plan",
        created_at=created_at,
    )
    db.add(request)
    await db.commit()
    return request


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_nudges_on_current_overdue_initial_approval():
    for check in (
        _exercise_monitor_nudges_leader_on_ack_timeout,
        _exercise_retried_item_still_nudged_when_leader_never_acks_again,
        _exercise_monitor_ack_timeout_uses_request_time_not_recent_activity,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_monitor_nudges_leader_on_ack_timeout(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=920,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=old,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    await _pending_initial_plan(db, item, slots, old)

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is not None
    assert item.escalation_reason is None


async def _exercise_retried_item_still_nudged_when_leader_never_acks_again(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    dispatched_at = datetime.utcnow() - timedelta(
        seconds=settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=819,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=dispatched_at,
        owner_slot_id=backend.id,
        dispatched_at=dispatched_at,
        ack_received_at=dispatched_at - timedelta(hours=1),
        updated_at=dispatched_at,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=dispatched_at)
    await _pending_initial_plan(db, item, slots, dispatched_at)

    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={
            architect.id: "wakeable",
            backend.id: "wakeable",
        },
    )

    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is not None
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leader_ack_write_refuses_changed_team_grace(db, monkeypatch):
    from sqlalchemy.sql.dml import Update

    preset, slots, scope = await _team(db)
    leader, owner = slots
    old = datetime.utcnow() - timedelta(seconds=settings.github_leader_ack_timeout_seconds + 10)
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=924, issue_title="Ack fixture", issue_url="u",
        github_updated_at=old, dispatch_status="dispatched", owner_slot_id=owner.id, dispatched_at=old,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    request = await _pending_initial_plan(db, item, slots, old)
    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=False))
    execute = db.execute
    preset_id = preset.id
    changed = False

    async def race(statement, *args, **kwargs):
        nonlocal changed
        if not changed and isinstance(statement, Update) and statement.table.name == "github_work_items":
            changed = True
            await execute(update(AgentTeamPreset).where(AgentTeamPreset.id == preset_id)
                          .values(github_nudge_grace_seconds=600).execution_options(synchronize_session=False))
            await db.commit()
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", race)
    await github_dispatch_service._monitor_leader_ack(db, scope, item, leader, request)
    await db.refresh(request)
    await db.refresh(item)
    assert changed
    assert request.status == "pending" and request.leader_ack_reminded_at is None
    assert request.leader_activity_extended_at is None
    assert item.dispatch_status == "dispatched" and item.last_nudge_at is None
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_leader_ack_waits_if_gap_arrives_during_activity_probe(db, monkeypatch):
    from app.services import host_time_away as away
    from tests.test_host_time_away import HOUR

    _preset, slots, scope = await _team(db)
    leader, owner = slots
    old = datetime.utcnow() - timedelta(seconds=settings.github_leader_ack_timeout_seconds + 10)
    item = GithubWorkItem(scope_id=scope.id, issue_number=925, issue_title="Ack fixture", issue_url="u",
                          github_updated_at=old, dispatch_status="dispatched", owner_slot_id=owner.id,
                          dispatched_at=old, updated_at=old, last_nudge_at=old)
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    request = await _pending_initial_plan(db, item, slots, old)
    host, controller = await _timer_clock(db)
    monkeypatch.setattr(away, "time_away", controller)

    async def gap_during_probe(*args, **kwargs):
        host.sleep(13 * HOUR)
        return False

    monkeypatch.setattr(github_dispatch_service, "_leader_is_active", gap_during_probe)
    await github_dispatch_service._monitor_leader_ack(db, scope, item, leader, request)
    assert controller.timers_wait(scope.preset_id)
    await db.refresh(item)
    await db.refresh(request)
    assert item.dispatch_status == "dispatched" and request.status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param(((None, 185, True), (60, 90, True)), id="escalated"),
    pytest.param(((None, 90, False),), id="waiting"),
])
async def test_monitor_escalates_leader_ack_after_nudge_grace(rows):
    for team_grace, age, escalated in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_monitor_escalates_leader_ack_after_nudge_grace(db, monkeypatch, team_grace, age, escalated)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_grace=}, {age=}, {escalated=}")
            raise


async def _check_monitor_escalates_leader_ack_after_nudge_grace(db, monkeypatch, team_grace, age, escalated):
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 180)
    preset, slots, scope = await _team(db)
    preset.github_nudge_grace_seconds = team_grace
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    nudged = datetime.utcnow() - timedelta(seconds=age)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=921,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=old,
        last_nudge_at=nudged,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    request = await _pending_initial_plan(db, item, slots, old)

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}),
        escalated, request)
    await db.refresh(item)
    assert item.dispatch_status == ("escalated" if escalated else "dispatched")
    assert item.escalation_reason == ("leader_ack_timeout" if escalated else None)
    await db.refresh(request)
    assert request.status == ("superseded" if escalated else "pending")


@pytest.mark.asyncio
async def test_monitor_design_item_uses_ack_multiplier(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    age = (
        settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    assert age < settings.github_leader_ack_timeout_seconds * settings.github_design_ack_multiplier
    old = datetime.utcnow() - timedelta(seconds=age)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=922,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        issue_type="design",
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=old,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    await _pending_initial_plan(db, item, slots, old)

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_no_ack_action_when_ack_received(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=923,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=datetime.utcnow(),
        ack_received_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is None
    assert item.escalation_reason is None


async def _exercise_monitor_ack_timeout_uses_request_time_not_recent_activity(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_leader_ack_timeout_seconds
        + settings.github_owner_registration_grace_seconds
        + 10
    )
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=924,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    await _pending_initial_plan(db, item, slots, old)

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.last_nudge_at is not None
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param(((None, None, 930, True), (120, None, 240, True)), id="nudged"),
    pytest.param(((None, None, 240, False), (120, 900, 240, False)), id="waiting"),
])
async def test_monitor_nudges_idle_owner_after_ack(rows):
    for team_idle, attempt_idle, age, nudged in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_monitor_nudges_idle_owner_after_ack(db, monkeypatch, team_idle, attempt_idle, age, nudged)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_idle=}, {attempt_idle=}, {age=}, {nudged=}")
            raise


async def _check_monitor_nudges_idle_owner_after_ack(db, monkeypatch, team_idle, attempt_idle, age, nudged):
    monkeypatch.setattr(settings, "github_owner_idle_timeout_seconds", 900)
    preset, slots, scope = await _team(db)
    preset.github_owner_idle_timeout_seconds = team_idle
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(seconds=age)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=930,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        updated_at=old,
        ack_received_at=old,
        delivery_policy={"owner_idle_seconds": attempt_idle} if attempt_idle is not None else None,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert (item.last_nudge_at is not None) is nudged
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("team_idle", "code"), [(None, None), (120, "effort_extension_no_recent_activity")])
async def test_effort_extension_freshness_uses_team_idle_window(db, monkeypatch, team_idle, code):
    from app.services.github_effort_limit_service import effort_limit_service

    monkeypatch.setattr(settings, "github_owner_idle_timeout_seconds", 900)
    preset, slots, scope = await _team(db)
    preset.github_owner_idle_timeout_seconds = team_idle
    now = datetime.utcnow()
    contact = now - timedelta(seconds=300)
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=933, issue_title="Effort fixture", issue_url="u",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=slots[1].id,
        ack_received_at=contact,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=contact)

    assert await effort_limit_service._read_activity(db, item, scope, now) == (code, contact)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_idle_owner_activity_resets_clock(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds + 30
    )
    nudged = old + timedelta(seconds=1)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=931,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        ack_received_at=old,
        last_nudge_at=nudged,
        updated_at=datetime.utcnow(),
    )
    db.add(item)
    await db.commit()

    await github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"
    assert item.escalation_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param(((None, None, 185, True), (60, None, 90, True)), id="escalated"),
    pytest.param(((None, None, 90, False), (60, 180, 90, False)), id="waiting"),
])
async def test_monitor_escalates_idle_owner_after_nudge_grace(rows):
    for team_grace, attempt_grace, age, escalated in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_monitor_escalates_idle_owner_after_nudge_grace(db, monkeypatch, team_grace, attempt_grace, age, escalated)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {team_grace=}, {attempt_grace=}, {age=}, {escalated=}")
            raise


async def _check_monitor_escalates_idle_owner_after_nudge_grace(db, monkeypatch, team_grace, attempt_grace, age, escalated):
    monkeypatch.setattr(settings, "github_nudge_grace_seconds", 180)
    preset, slots, scope = await _team(db)
    preset.github_nudge_grace_seconds = team_grace
    architect, backend = slots[0], slots[1]
    old = datetime.utcnow() - timedelta(
        seconds=settings.github_owner_idle_timeout_seconds + 60
    )
    nudged = datetime.utcnow() - timedelta(seconds=age)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=932,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=old,
        owner_slot_id=backend.id,
        dispatched_at=old,
        ack_received_at=old,
        updated_at=old,
        last_nudge_at=nudged,
        delivery_policy={"owner_nudge_grace_seconds": attempt_grace} if attempt_grace is not None else None,
    )
    db.add(item)
    await db.commit()
    await _lease_for(db, scope, item, lease_last_owner_contact_at=old)

    await _timer_after_host_gap(db, item, lambda: github_dispatch_service.monitor_dispatched(
        db, scope, preset_slots=slots, wake_state_by_slot={architect.id: "wakeable", backend.id: "wakeable"}), escalated)
    await db.refresh(item)
    assert item.dispatch_status == ("escalated" if escalated else "dispatched")
    assert item.escalation_reason == ("owner_idle_timeout" if escalated else None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_monitor_preserves_work_without_current_leader_refusal():
    for check in (
        _exercise_monitor_leaves_item_when_leader_reachable,
        _exercise_monitor_leaves_item_when_leader_not_registered_yet,
    ):
        async with _database() as db:
            await check(db)


async def _exercise_monitor_leaves_item_when_leader_reachable(db):
    preset, slots, scope = await _team(db)
    architect = slots[0]
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=51,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=datetime.utcnow(),
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()
    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={architect.id: "wakeable", slots[1].id: "wakeable"},
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"


async def _exercise_monitor_leaves_item_when_leader_not_registered_yet(db):
    preset, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=52,
        issue_title="x",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="dispatched",
        first_brief_at=datetime.utcnow(),
        owner_slot_id=slots[1].id,
    )
    db.add(item)
    await db.commit()
    await github_dispatch_service.monitor_dispatched(
        db,
        scope,
        preset_slots=slots,
        wake_state_by_slot={slots[1].id: "wakeable"},
    )
    await db.refresh(item)
    assert item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pending_queues_when_no_workspace_is_available(tmp_path_factory):
    missing_workspace_rows = (False, True)
    for missing_workspace in missing_workspace_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            async with _database() as db:
                await _check_dispatch_pending_queues_when_no_workspace_is_available(db, tmp_path, missing_workspace)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {missing_workspace=}")
            raise


async def _check_dispatch_pending_queues_when_no_workspace_is_available(db, tmp_path, missing_workspace):
    preset, slots, scope = await _team(db)
    await db.execute(delete(GithubWorkspace).where(GithubWorkspace.scope_id == scope.id))
    if missing_workspace:
        db.add(GithubWorkspace(
            scope_id=scope.id, path=str(tmp_path / "missing"), enabled=False,
            provision_error="Previous checkout reset failed",
        ))
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=950,
        issue_title="No workspace",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    async def fake_launcher(*_args, **_kwargs):
        raise AssertionError("launcher must not run without a workspace")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={950: ["area:backend"]},
    )

    assert item.dispatch_status == "pending"
    assert item.pending_reason == "queued_no_workspace"
    await db.refresh(item)
    assert item.workspace_wait_reason == ("workspace_missing" if missing_workspace else "no_free_workspace")
    assert item.owner_slot_id == slots[1].id
    assert item.routing_method == "label"


@pytest.mark.invariant
@pytest.mark.parametrize("shared_area", [False, True], ids=["changed-label", "free-area-alternative"])
@pytest.mark.asyncio
async def test_prepared_dispatch_reuses_persisted_owner_head_and_route(db, monkeypatch, shared_area):
    preset, slots, scope = await _team(db)
    owner = slots[1]
    labels = ["changed-label"]
    if shared_area:
        owner = await _slot(db, preset, 2, "Prepared backend", area_labels=["area:backend"])
        slots.append(owner)
        labels = ["area:backend"]
    nonce = "0123456789abcdef"
    head = f"deck/slot-{owner.id}/issue-960-{nonce}"
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=960,
        issue_title="Prepared",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        owner_slot_id=owner.id,
        routing_method="label",
        dispatch_nonce=nonce,
        dispatch_head_ref=head,
        dispatch_base_ref="origin/master",
        approval_round_count=1,
        first_brief_at=None if shared_area else datetime.utcnow(),  # only started work keeps an owner without the area
    )
    db.add(item)
    await db.commit()

    async def forbidden_route(*_args, **_kwargs):
        raise AssertionError("prepared attempts must not be re-routed")

    monkeypatch.setattr(github_dispatch_service, "route_item", forbidden_route)
    captured = {}

    class _Result:
        launch_id = 960
        items = []

    async def fake_launcher(db_, preset_id, request):
        captured["request"] = request
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={960: labels},
    )

    request = captured["request"]
    assert request.slot_ids == [owner.id]
    assert request.slot_prompt_overrides[owner.id].count(head) >= 1
    assert item.owner_slot_id == owner.id
    assert item.routing_method == "label"
    assert item.dispatch_nonce == nonce
    assert item.dispatch_head_ref == head


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_torn_attempt_escalates_without_aborting_next_item(db):
    _, slots, scope = await _team(db)
    torn = GithubWorkItem(
        scope_id=scope.id,
        issue_number=961,
        issue_title="Torn",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        owner_slot_id=slots[1].id,
        routing_method="label",
        dispatch_nonce="0123456789abcdef",
        approval_round_count=1,
    )
    healthy = GithubWorkItem(
        scope_id=scope.id,
        issue_number=962,
        issue_title="Healthy",
        issue_url="u",
        github_updated_at=datetime.utcnow() + timedelta(microseconds=1),
        dispatch_status="pending",
    )
    db.add_all([torn, healthy])
    await db.commit()

    class _Result:
        launch_id = 962
        items = []

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={962: ["area:backend"]},
    )

    assert torn.dispatch_status == "escalated"
    assert torn.escalation_reason == "plan_blocked"
    assert torn.dispatch_nonce == "0123456789abcdef"
    assert torn.dispatch_head_ref is None
    assert healthy.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_disabled_prepared_owner_keeps_attempt_and_lease(db):
    _, slots, scope = await _team(db)
    owner = slots[1]
    owner.enabled = False
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=963,
        issue_title="Unavailable owner",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
        owner_slot_id=owner.id,
        routing_method="label",
        dispatch_nonce="0123456789abcdef",
        dispatch_head_ref=f"deck/slot-{owner.id}/issue-963-0123456789abcdef",
        dispatch_base_ref="origin/master",
        approval_round_count=1,
    )
    db.add(item)
    await db.flush()
    workspace = await github_workspace_service.acquire(db, scope, item)
    await db.commit()

    async def forbidden_launcher(*_args, **_kwargs):
        raise AssertionError("unavailable prepared owners must not launch")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=forbidden_launcher,
    )

    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "prepared_owner_unavailable"
    assert "Do not retry" in item.status_note
    assert item.dispatch_head_ref in item.status_note
    assert workspace.leased_item_id == item.id


async def _exercise_known_launch_failure_releases_workspace():
    launch_status_rows = (
        'failed',
        'blocked',
        'blocked_provider_unavailable',
        'blocked_agent_mail_not_configured',
        'blocked_opencode_version_unsupported',
        'skipped_disabled',
    )
    for launch_status in launch_status_rows:
        try:
            async with _database() as db:
                await _check_known_launch_failure_releases_workspace(db, launch_status)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {launch_status=}")
            raise


async def _check_known_launch_failure_releases_workspace(db, launch_status):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=951,
        issue_title="Launch failure",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = launch_status
        tmux_target = None

    class _Result:
        launch_id = 951
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={951: ["area:backend"]},
    )

    workspace = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.scope_id == scope.id).order_by(GithubWorkspace.id)
        )
    ).scalars().first()
    assert item.dispatch_status == "failed"
    assert workspace.leased_item_id is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("launch_status_rows", [
    pytest.param(('pending_registration',), id="pending-registration"),
    pytest.param(('reused', 'spawned'), id="launched"),
])
async def test_success_or_unknown_launch_status_retains_workspace(launch_status_rows):
    for launch_status in launch_status_rows:
        try:
            async with _database() as db:
                await _check_success_or_unknown_launch_status_retains_workspace(db, launch_status)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {launch_status=}")
            raise


async def _check_success_or_unknown_launch_status_retains_workspace(db, launch_status):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=952,
        issue_title="Launch",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = launch_status
        tmux_target = "deck:0.0" if launch_status != "spawned" else None

    class _Result:
        launch_id = 952
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={952: ["area:backend"]},
    )

    workspace = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id)
        )
    ).scalar_one()
    assert workspace.path == "/tmp/r-ws-1"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_tmux_target_vetoes_release_for_failure_status(db):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=953,
        issue_title="Ambiguous launch",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    class _LaunchItem:
        status = "failed"
        tmux_target = "deck:0.0"

    class _Result:
        launch_id = 953
        items = [_LaunchItem()]

    async def fake_launcher(*_args, **_kwargs):
        return _Result()

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={953: ["area:backend"]},
    )

    workspace = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id)
        )
    ).scalar_one()
    assert workspace.path == "/tmp/r-ws-1"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_value_error_releases_lease_immediately(db):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=954,
        issue_title="Plan blocked",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    async def fake_launcher(*_args, **_kwargs):
        raise ValueError("blocked plan")

    await dispatch_ready(
        db,
        scope,
        slots,
        launcher=fake_launcher,
        labels={954: ["area:backend"]},
    )

    workspaces = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.scope_id == scope.id)
        )
    ).scalars().all()
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "plan_blocked"
    assert all(workspace.leased_item_id != item.id for workspace in workspaces)
    assert await github_workspace_service.reclaim_stale(db, scope) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_unexpected_launch_exception_retains_lease_and_escalates(db):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=955,
        issue_title="Unknown launch",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
        dispatch_status="pending",
    )
    db.add(item)
    await db.commit()

    async def fake_launcher(*_args, **_kwargs):
        raise RuntimeError("commit failed after spawn")

    with pytest.raises(RuntimeError, match="commit failed after spawn"):
        await dispatch_ready(
            db,
            scope,
            slots,
            launcher=fake_launcher,
            labels={955: ["area:backend"]},
        )

    workspace = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id)
        )
    ).scalar_one()
    assert item.dispatch_status == "escalated"
    assert item.escalation_reason == "launch_outcome_unknown"
    assert workspace.leased_item_id == item.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_number", "scope_options", "included", "excluded"),
    [
        pytest.param(
            956,
            {
                "builds_out_of_tree": True,
                "build_dir_template": "build-{issue_number}",
                "build_command_hint": "meson compile -C {build_dir} -j{parallelism}",
                "max_build_parallelism": 4,
            },
            ("build-956", "meson compile -C build-956 -j4", "Cap build parallelism at -j4"),
            (),
            id="out-of-tree",
        ),
        pytest.param(
            957,
            {
                "builds_out_of_tree": False,
                "build_command_hint": "make -C {build_dir} -j{parallelism}",
            },
            ("Only one build may run in this workspace at a time",),
            ("build-957",),
            id="in-tree",
        ),
        pytest.param(
            958,
            {
                "builds_out_of_tree": True,
                "build_dir_template": "build-{issue_number",
                "build_command_hint": "make -C {build_dir} -j{parallelism}",
            },
            ("Issue: #958",),
            ("make -C",),
            id="malformed-template",
        ),
    ],
)
async def test_dispatch_brief_build_guidance(db, issue_number, scope_options, included, excluded):
    _, slots, scope = await _team(db)
    for name, value in scope_options.items():
        setattr(scope, name, value)
    item = GithubWorkItem(
        scope_id=scope.id,
        issue_number=issue_number,
        issue_title="Build",
        issue_url="u",
        github_updated_at=datetime.utcnow(),
    )
    workspace = (
        await db.execute(
            select(GithubWorkspace).where(GithubWorkspace.scope_id == scope.id).order_by(GithubWorkspace.id)
        )
    ).scalars().first()

    brief = github_dispatch_service._dispatch_brief(
        item,
        scope,
        workspace,
        owner_slot_id=slots[1].id,
        preset_slots=slots,
    )

    for text in included:
        assert text in brief
    for text in excluded:
        assert text not in brief


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["shared_owner", "same_item", "distinct_owners", "repo_cap"])
async def test_concurrent_dispatch_claims_before_workspace_effects(tmp_path, monkeypatch, case):
    """Two independent WAL connections reach the old race at the same time."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dispatch.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def pragmas(connection, _):
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with maker() as db:
        preset, slots, scope = await _team(db)
        other_scope = scope
        other_owner = slots[1]
        if case in {"shared_owner", "distinct_owners"}:
            other_scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="website",
                repo_path="/tmp/website", github_auth_mode="ambient", base_ref="origin/master")
            db.add(other_scope); await db.flush()
            db.add(GithubWorkspace(scope_id=other_scope.id, path="/tmp/website-ws"))
        if case in {"distinct_owners", "repo_cap"}:
            other_owner = AgentTeamSlot(preset_id=preset.id, position=2, display_name="Second owner",
                provider="claude-code", repo_id="website", repo_path="/tmp/website", repo_name="website",
                area_labels=["area:website"], enabled=True)
            db.add(other_owner); await db.flush()
        if case == "repo_cap":
            scope.max_concurrent_dispatched = 1
        scope.github_auth_mode = "ambient"
        first = GithubWorkItem(scope_id=scope.id, issue_number=9000, issue_title="First", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="pending")
        db.add(first); await db.flush()
        second = first
        if case != "same_item":
            second = GithubWorkItem(scope_id=other_scope.id,
                issue_number=9001 if case == "repo_cap" else 9000,
                issue_title="Second", issue_url="v", github_updated_at=datetime.utcnow(), dispatch_status="pending")
            db.add(second)
        await db.commit()
        scope_ids = (scope.id, other_scope.id)
        preset_id, before_revision = preset.id, preset.updated_at

    arrived, gate = 0, asyncio.Event()

    async def reach_claim(*_args):
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), timeout=10)
        return None

    reset, configure = AsyncMock(), AsyncMock()
    brief = AsyncMock()
    launcher = AsyncMock(return_value=SimpleNamespace(launch_id=None, items=[]))
    monkeypatch.setattr(github_dispatch_service, "_session_ambiguity_note", reach_claim)
    monkeypatch.setattr(github_dispatch_service, "store_assignment", brief)
    monkeypatch.setattr(github_workspace_service, "reset_workspace", reset)
    monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", configure)

    written, read_at = (asyncio.Event(), asyncio.Event()), datetime.utcnow() - timedelta(minutes=1)

    def write_in_the_bad_order(db, index):
        """The round that began first writes its time last, and only then the other one goes on."""
        execute, commit = db.execute, db.commit

        async def execute_in_order(statement, *args, **kwargs):
            if index == 0 and statement.is_update:
                await asyncio.wait_for(written[1].wait(), timeout=10)
            return await execute(statement, *args, **kwargs)

        async def commit_in_order():
            await commit()
            written[index].set()
            await asyncio.wait_for(written[0].wait(), timeout=10)

        db.execute, db.commit = execute_in_order, commit_in_order

    async def dispatch(index):
        async with maker() as db:
            write_in_the_bad_order(db, index)
            scope = await db.get(TeamGithubScope, scope_ids[index])
            slots = list((await db.scalars(select(AgentTeamSlot).where(
                AgentTeamSlot.preset_id == preset_id))).all())
            label = "area:website" if index == 1 and case in {"distinct_owners", "repo_cap"} else "area:backend"
            labels = {9000: ["area:backend"], 9001: ["area:website"]} if case == "repo_cap" else {9000: [label]}
            await dispatch_ready(db, scope, slots, launcher=launcher,
                labels=labels, read_at=read_at)

    try:
        await asyncio.wait_for(asyncio.gather(dispatch(0), dispatch(1)), timeout=20)
        expected = 2 if case == "distinct_owners" else 1
        assert launcher.await_count == brief.await_count == reset.await_count == configure.await_count == expected
        async with maker() as db:
            items = list((await db.scalars(select(GithubWorkItem))).all())
            assert sum(item.dispatch_status == "dispatched" for item in items) == expected
            assert await db.scalar(select(func.count()).select_from(GithubWorkspace).where(
                GithubWorkspace.leased_item_id.is_not(None))) == expected
            assert (await db.get(AgentTeamPreset, preset_id)).updated_at == before_revision
            if case in {"shared_owner", "repo_cap"}:
                waiting = next(item for item in items if item.dispatch_status == "pending")
                assert waiting.pending_reason == ("queued_repo_cap" if case == "repo_cap" else "queued_slot_busy")
                assert waiting.dispatch_nonce is None
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("gate_rows", [
    pytest.param(('off',), id="autonomy-off"),
    pytest.param(('hold',), id="external-hold"),
    pytest.param(('owner', 'leader'), id="participant-changed"),
])
async def test_dispatch_rechecks_authority_after_workspace_preparation(tmp_path_factory, gate_rows):
    for gate in gate_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_dispatch_rechecks_authority_after_workspace_preparation(db, monkeypatch, tmp_path, gate)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {gate=}")
            raise


async def _check_dispatch_rechecks_authority_after_workspace_preparation(db, monkeypatch, tmp_path, gate):
    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = True
    item = GithubWorkItem(scope_id=scope.id, issue_number=9010, issue_title="Paused", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending")
    db.add(item); await db.commit()
    marker = tmp_path / "hold.json"
    monkeypatch.setattr(settings, "github_coordination_hold_paths", [str(marker)])
    monkeypatch.setattr(settings, "github_recovery_only_attempt", "")

    async def change_authority(*_args, **_kwargs):
        if gate == "off":
            preset.autonomy_enabled = False
        elif gate == "hold":
            marker.write_text("{}")
        elif gate == "owner":
            slots[1].enabled = False
        else:
            slots[0].enabled = False
        await db.commit()

    monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", change_authority)
    launcher = AsyncMock()
    await dispatch_ready(db, scope, slots, launcher=launcher, require_autonomy=True, labels={9010: ["area:backend"]})
    await db.refresh(item)
    assert launcher.await_count == 0
    assert (item.dispatch_status, item.first_brief_at) == ("pending", None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_initiation_refuses_an_under_tier_target(db, monkeypatch):
    _, (owner, target), scope = await _team(db)
    target.capability_tier = "low"
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=9020, issue_title="Handoff", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched",
        owner_slot_id=owner.id, issue_difficulty="high",
    )
    db.add(item)
    await db.commit()
    notify = AsyncMock()
    monkeypatch.setattr(github_dispatch_service, "_notify_handoff", notify)

    with pytest.raises(ResumeAttemptError) as refusal:
        await github_dispatch_service.initiate_handoff(
            db, item, scope, initiating_slot_id=owner.id, target_slot_id=target.id,
        )

    assert refusal.value.block_code == "handoff_target_below_difficulty"
    await db.refresh(item)
    assert item.owner_slot_id == owner.id and item.handoff_state is None
    assert item.handoff_target_slot_id is None
    notify.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_busy_handoff_queues_without_inviting_acceptance(db, monkeypatch):
    _, slots, scope = await _team(db)
    current = GithubWorkItem(scope_id=scope.id, issue_number=9020, issue_title="Handoff", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=slots[0].id)
    busy = GithubWorkItem(scope_id=scope.id, issue_number=9021, issue_title="Busy", issue_url="v",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=slots[1].id)
    db.add_all([current, busy]); await db.commit()
    notice = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "send_direct_message", notice)
    await github_dispatch_service.initiate_handoff(db, current, scope,
        initiating_slot_id=slots[0].id, target_slot_id=slots[1].id)
    assert current.owner_slot_id == slots[0].id
    assert current.handoff_state == "queued" and current.handoff_target_slot_id == slots[1].id
    deadline = current.handoff_expires_at
    assert deadline == current.updated_at + timedelta(minutes=30)
    await github_dispatch_service.initiate_handoff(db, current, scope,
        initiating_slot_id=slots[0].id, target_slot_id=slots[1].id)
    assert current.handoff_expires_at == deadline
    workspace = AsyncMock()
    monkeypatch.setattr(github_workspace_service, "get_leased_workspace", workspace)
    with pytest.raises(ValueError, match="handoff state changed"):
        await github_dispatch_service.accept_handoff(db, current, slots[1].id,
            accepting_pane_pid=202, accepting_pane_proc_start="2002")
    notice.assert_not_awaited()
    workspace.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_queued_handoff_waits_for_unavailable_target():
    target_state_rows = ('busy', 'disabled', 'retiered')
    for target_state in target_state_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_queued_handoff_waits_for_unavailable_target(db, monkeypatch, target_state)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {target_state=}")
            raise


async def _check_queued_handoff_waits_for_unavailable_target(db, monkeypatch, target_state):
    _, (owner, target), scope = await _team(db)
    now = datetime.utcnow()
    queued = GithubWorkItem(
        scope_id=scope.id, issue_number=9020, issue_title="Handoff", issue_url="u",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=owner.id,
        handoff_state="queued", handoff_target_slot_id=target.id,
        handoff_expires_at=now + timedelta(minutes=30),
    )
    db.add(queued)
    if target_state == "busy":
        db.add(GithubWorkItem(
            scope_id=scope.id, issue_number=9021, issue_title="Busy", issue_url="v",
            github_updated_at=now, dispatch_status="dispatched", owner_slot_id=target.id,
        ))
    elif target_state == "disabled":
        target.enabled = False
    await db.commit()
    notice = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "send_direct_message", notice)
    if target_state == "retiered":
        queued.issue_difficulty = "high"
        await db.commit()
        slot_is_busy = github_dispatch_service.slot_is_busy

        async def lower_tier_after_target_read(*args, **kwargs):
            busy = await slot_is_busy(*args, **kwargs)
            if kwargs.get("exclude_item_id") == queued.id:
                target.capability_tier = "low"
                await db.flush()
            return busy

        monkeypatch.setattr(github_dispatch_service, "slot_is_busy", lower_tier_after_target_read)

    await dispatch_ready(db, scope, [owner, target])

    assert queued.handoff_state == "queued"
    assert queued.owner_slot_id == owner.id
    assert queued.handoff_target_slot_id == target.id
    assert queued.handoff_expires_at == now + timedelta(minutes=30)
    notice.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_oldest_queued_handoff_gets_target_across_repository_scopes(db, monkeypatch):
    preset, (first_owner, target), first_scope = await _team(db)
    second_scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="second", repo_path="/tmp/second")
    second_owner = AgentTeamSlot(
        preset_id=preset.id, position=2, display_name="Second owner", provider="codex-cli",
        repo_id="second", repo_path="/tmp/second", repo_name="second", enabled=True,
    )
    db.add_all([second_scope, second_owner])
    await db.flush()
    now = datetime.utcnow()
    older = GithubWorkItem(
        scope_id=first_scope.id, issue_number=9020, issue_title="Older handoff", issue_url="u",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=first_owner.id,
        handoff_state="queued", handoff_target_slot_id=target.id,
        handoff_expires_at=now + timedelta(minutes=15),
    )
    newer = GithubWorkItem(
        scope_id=second_scope.id, issue_number=9021, issue_title="Newer handoff", issue_url="v",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=second_owner.id,
        handoff_state="queued", handoff_target_slot_id=target.id,
        handoff_expires_at=now + timedelta(minutes=30),
    )
    db.add_all([newer, older])
    await db.commit()
    notice = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "send_direct_message", notice)
    slots = [first_owner, target, second_owner]

    await dispatch_ready(db, second_scope, slots)
    assert newer.handoff_state == older.handoff_state == "queued"
    notice.assert_not_awaited()

    await dispatch_ready(db, first_scope, slots)
    await dispatch_ready(db, second_scope, slots)
    assert older.handoff_state == "pending"
    assert newer.handoff_state == "queued"
    notice.assert_awaited_once()
    assert notice.await_args.kwargs["payload"]["work_item_id"] == older.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_inactive_handoff_source_releases_reservation():
    rows = (
        ('finished-source', ('merged', False, True)),
        ('retry-requested', ('dispatched', True, True)),
        ('disabled-scope', ('dispatched', False, False)),
    )
    for row_name, (source_status, retry_requested, scope_enabled) in rows:
        try:
            async with _database() as db:
                await _check_inactive_handoff_source_releases_reservation(db, source_status, retry_requested, scope_enabled)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {row_name=}")
            raise


async def _check_inactive_handoff_source_releases_reservation(db, source_status, retry_requested, scope_enabled):
    _, (owner, target), scope = await _team(db)
    now = datetime.utcnow()
    queued = GithubWorkItem(
        scope_id=scope.id, issue_number=9020, issue_title="Handoff", issue_url="u",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=owner.id,
        handoff_state="queued", handoff_target_slot_id=target.id,
        handoff_expires_at=now + timedelta(minutes=30),
    )
    db.add(queued)
    await db.commit()
    assert await github_dispatch_service.slot_is_busy(db, target.id)

    queued.dispatch_status = source_status
    queued.retry_requested_at = now if retry_requested else None
    scope.enabled = scope_enabled
    await db.commit()

    assert not await github_dispatch_service.slot_is_busy(db, target.id)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("record", [True, False], ids=["stored gap", "gap not noticed yet"])
async def test_a_queued_handoff_outlives_a_gap(db, monkeypatch, record):
    _, (owner, target), scope = await _team(db)
    slept = datetime.utcnow() - timedelta(hours=13)
    queued = GithubWorkItem(scope_id=scope.id, issue_number=9023, issue_title="Handoff", issue_url="u",
        github_updated_at=slept, dispatch_status="dispatched", owner_slot_id=owner.id,
        handoff_state="queued", handoff_target_slot_id=target.id, handoff_expires_at=slept + timedelta(minutes=10))
    db.add(queued)
    await db.commit()
    monkeypatch.setattr(agent_mail_service, "send_direct_message", AsyncMock())
    await start_without_database(monkeypatch)
    await dispatch_ready(db, scope, [owner, target])
    assert queued.handoff_state == "queued"
    await asleep(db.bind, monkeypatch, record=record)
    await db.refresh(queued)
    assert await github_dispatch_service.slot_is_busy(db, target.id)
    if not record:  # the same request again: past its plain end, and the gap can still move that end
        other = GithubWorkItem(scope_id=scope.id, issue_number=9024, issue_title="Other work", issue_url="u",
            github_updated_at=slept, dispatch_status="dispatched", owner_slot_id=target.id)
        db.add(other)
        await db.commit()
        with pytest.raises(HTTPException) as refused:
            await github_dispatch_service.initiate_handoff(
                db, queued, scope, initiating_slot_id=owner.id, target_slot_id=target.id)
        assert (refused.value.status_code, refused.value.detail) == (503, "database_busy")
        await db.rollback()
        for row in (queued, scope, owner, target, other):
            await db.refresh(row)
        assert queued.handoff_state == "queued" and queued.handoff_expires_at < datetime.utcnow()
        await db.delete(other)
        await db.commit()
    await dispatch_ready(db, scope, [owner, target])
    assert (queued.handoff_state, queued.handoff_target_slot_id) == ("pending", target.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_expired_handoff_releases_target_before_cleanup(db, monkeypatch):
    _, slots, scope = await _team(db)
    target_id = slots[1].id
    now = datetime.utcnow()
    queued = GithubWorkItem(scope_id=scope.id, issue_number=9022, issue_title="Handoff", issue_url="u",
        github_updated_at=now, dispatch_status="dispatched", owner_slot_id=slots[0].id,
        handoff_state="queued", handoff_target_slot_id=target_id,
        handoff_expires_at=now + timedelta(minutes=1))
    db.add(queued)
    await db.commit()
    assert await github_dispatch_service.slot_is_busy(db, target_id)
    queued.handoff_expires_at = now - timedelta(minutes=1)
    await db.commit()
    assert not await github_dispatch_service.slot_is_busy(db, target_id)

    notice = AsyncMock()
    monkeypatch.setattr(agent_mail_service, "send_direct_message", notice)
    await dispatch_ready(db, scope, slots)
    assert (queued.handoff_state, queued.handoff_target_slot_id, queued.handoff_expires_at) == (None, None, None)
    assert queued.owner_slot_id == slots[0].id
    notice.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_queued_handoff_wins_concurrent_dispatch_claim_across_scopes(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as db:
            preset, slots, scope = await _team(db)
            other_scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="other",
                repo_path="/tmp/other")
            db.add(other_scope)
            await db.flush()
            target_id = slots[1].id
            now = datetime.utcnow()
            source = GithubWorkItem(scope_id=scope.id, issue_number=9023, issue_title="Handoff", issue_url="u",
                github_updated_at=now, dispatch_status="dispatched", owner_slot_id=slots[0].id)
            busy = GithubWorkItem(scope_id=other_scope.id, issue_number=9024, issue_title="Busy", issue_url="v",
                github_updated_at=now, dispatch_status="dispatched", owner_slot_id=target_id)
            candidate = GithubWorkItem(scope_id=other_scope.id, issue_number=9025, issue_title="New", issue_url="w",
                github_updated_at=now)
            db.add_all([source, busy, candidate])
            await db.commit()
            notice = AsyncMock()
            monkeypatch.setattr(agent_mail_service, "send_direct_message", notice)
            await github_dispatch_service.initiate_handoff(db, source, scope,
                initiating_slot_id=slots[0].id, target_slot_id=target_id)
            assert source.handoff_state == "queued"
            notice.assert_not_awaited()
            busy.dispatch_status = "merged"
            await db.commit()
            source_id, scope_id = source.id, scope.id
            candidate_id, candidate_scope_id = candidate.id, other_scope.id

        have_claim_lock, promotion_started = asyncio.Event(), asyncio.Event()
        lock_team = dispatch_module._lock_dispatch_team

        async def synchronize_claim_and_promotion(db, preset_id):
            if db.info.get("claim"):
                await lock_team(db, preset_id)
                have_claim_lock.set()
                await asyncio.wait_for(promotion_started.wait(), timeout=5)
            else:
                await asyncio.wait_for(have_claim_lock.wait(), timeout=5)
                promotion_started.set()
                await lock_team(db, preset_id)

        monkeypatch.setattr(dispatch_module, "_lock_dispatch_team", synchronize_claim_and_promotion)

        async def claim():
            async with maker(info={"claim": True}) as session:
                scope = await session.get(TeamGithubScope, candidate_scope_id)
                candidate = await session.get(GithubWorkItem, candidate_id)
                return await claim_start(
                    session, scope, candidate, owner_slot_id=target_id, routing_method="label", require_autonomy=False,
                )

        async def promote():
            async with maker() as session:
                scope = await session.get(TeamGithubScope, scope_id)
                await github_dispatch_service._advance_queued_handoffs(session, scope, require_autonomy=False)

        claimed, _ = await asyncio.wait_for(asyncio.gather(claim(), promote()), timeout=10)
        assert not claimed
        async with maker() as db:
            source = await db.get(GithubWorkItem, source_id)
            candidate = await db.get(GithubWorkItem, candidate_id)
            assert (source.handoff_state, source.handoff_target_slot_id, source.handoff_expires_at) == (
                "pending", target_id, None,
            )
            assert candidate.dispatch_status == "pending"
            assert candidate.pending_reason == "queued_slot_busy"
        notice.assert_awaited_once()
        assert notice.await_args.kwargs["payload"]["work_item_id"] == source_id
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_withdrawal_releases_the_target_in_the_dispatch_transaction(wal_dispatch_sessions, monkeypatch):
    from app.services import github_coordination_service as coordination

    maker = wal_dispatch_sessions
    async with maker() as db:
        preset, slots, scope = await _team(db)
        target_id = slots[1].id
        other = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="other", repo_path="/tmp/other")
        db.add(other)
        await db.flush()
        now = datetime.utcnow()
        source = GithubWorkItem(scope_id=scope.id, issue_number=9031, issue_title="Handoff", issue_url="u",
            github_updated_at=now, dispatch_status="dispatched", owner_slot_id=slots[0].id, dispatch_nonce="attempt",
            handoff_state="queued", handoff_target_slot_id=target_id, handoff_expires_at=now + timedelta(minutes=10))
        candidate = GithubWorkItem(scope_id=other.id, issue_number=9032, issue_title="New", issue_url="v",
            github_updated_at=now)
        db.add_all([source, candidate])
        await db.commit()
        source_id, scope_id, candidate_id, other_id = source.id, scope.id, candidate.id, other.id
        assert await github_dispatch_service.slot_is_busy(db, target_id)

    locked, claim_started = asyncio.Event(), asyncio.Event()
    original_lock = dispatch_module._lock_dispatch_team
    require_leader = AsyncMock(return_value=SimpleNamespace(id=9, member_id=8))
    monkeypatch.setattr(coordination.github_coordination_service, "require_leader", require_leader)

    async def serialize(db, preset_id):
        if db.info.get("withdraw"):
            await original_lock(db, preset_id)
            locked.set()
            await asyncio.wait_for(claim_started.wait(), timeout=5)
        else:
            await asyncio.wait_for(locked.wait(), timeout=5)
            claim_started.set()
            await original_lock(db, preset_id)
            assert await db.scalar(select(FactoryAuditEvent.id).where(
                FactoryAuditEvent.item_id == source_id,
                FactoryAuditEvent.sanitized_reason == "queued handoff withdrawn",
            ))

    monkeypatch.setattr(dispatch_module, "_lock_dispatch_team", serialize)

    async def withdraw():
        async with maker(info={"withdraw": True}) as db:
            await github_dispatch_service.withdraw_queued_handoff(
                db, await db.get(GithubWorkItem, source_id), await db.get(TeamGithubScope, scope_id),
                leader_session=SimpleNamespace(id=9, member_id=8),
            )

    async def claim():
        async with maker() as db:
            return await claim_start(
                db, await db.get(TeamGithubScope, other_id), await db.get(GithubWorkItem, candidate_id),
                owner_slot_id=target_id, routing_method="label", require_autonomy=False,
            )

    _, claimed = await asyncio.wait_for(asyncio.gather(withdraw(), claim()), timeout=10)
    assert claimed
    require_leader.assert_awaited_once()
    async with maker() as db:
        source = await db.get(GithubWorkItem, source_id)
        candidate = await db.get(GithubWorkItem, candidate_id)
        assert source.handoff_state is None and source.handoff_target_slot_id is None
        assert candidate.dispatch_status == "dispatched" and candidate.owner_slot_id == target_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_withdrawal_refuses_changed_or_expired_queue(tmp_path_factory):
    queue_rows = ('expiry_moved', 'expired')
    for queue in queue_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _wal_dispatch_sessions(tmp_path) as wal_dispatch_sessions:
                    await _check_handoff_withdrawal_refuses_changed_or_expired_queue(wal_dispatch_sessions, monkeypatch, queue)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {queue=}")
            raise


async def _check_handoff_withdrawal_refuses_changed_or_expired_queue(wal_dispatch_sessions, monkeypatch, queue):
    from app.services import github_coordination_service as coordination

    maker = wal_dispatch_sessions
    leader = SimpleNamespace(id=9, member_id=8)
    monkeypatch.setattr(coordination.github_coordination_service, "require_leader", AsyncMock(return_value=leader))
    async with maker() as db:
        _, slots, scope = await _team(db)
        now = datetime.utcnow()
        expires_at = now + timedelta(minutes=10 if queue == "expiry_moved" else -1)
        target_id = slots[1].id
        item = GithubWorkItem(scope_id=scope.id, issue_number=9033, issue_title="Handoff", issue_url="u",
            github_updated_at=now, dispatch_status="dispatched", owner_slot_id=slots[0].id, dispatch_nonce="attempt",
            handoff_state="queued", handoff_target_slot_id=target_id, handoff_expires_at=expires_at)
        db.add(item)
        await db.commit()
        item_id = item.id

        if queue == "expiry_moved":
            current_expiry = expires_at + timedelta(minutes=2)
            lock = dispatch_module._lock_dispatch_team

            async def move_queue_before_lock(session, preset_id):
                await session.commit()
                async with maker() as other:
                    await other.execute(update(GithubWorkItem).where(
                        GithubWorkItem.id == item_id,
                    ).values(handoff_expires_at=current_expiry))
                    await other.commit()
                await lock(session, preset_id)

            monkeypatch.setattr(dispatch_module, "_lock_dispatch_team", move_queue_before_lock)
            refusal = "handoff_context_changed"
        else:
            current_expiry = expires_at
            refusal = "handoff_not_queued"

        with pytest.raises(coordination.CoordinationError, match=refusal):
            await github_dispatch_service.withdraw_queued_handoff(db, item, scope, leader_session=leader)
        await db.rollback()

    async with maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        assert (item.handoff_state, item.handoff_target_slot_id, item.handoff_expires_at) == (
            "queued", target_id, current_expiry,
        )
        assert await db.scalar(select(FactoryAuditEvent.id).where(FactoryAuditEvent.item_id == item_id)) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_committed_start_without_brief_is_released_before_later_start(db, monkeypatch):
    _, slots, scope = await _team(db)
    item = GithubWorkItem(scope_id=scope.id, issue_number=9030, issue_title="Interrupted start", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending")
    db.add(item); await db.commit()
    assert await claim_start(db, scope, item,
        owner_slot_id=slots[1].id, routing_method="label", require_autonomy=False)
    reset, launcher = AsyncMock(), AsyncMock(return_value=SimpleNamespace(launch_id=None, items=[]))
    monkeypatch.setattr(github_workspace_service, "reset_workspace", reset)
    maker = async_sessionmaker(db.bind, expire_on_commit=False)
    async with maker() as restarted:
        refreshed_scope = await restarted.get(TeamGithubScope, scope.id)
        refreshed_slots = list((await restarted.scalars(select(AgentTeamSlot))).all())
        await dispatch_ready(restarted, refreshed_scope, refreshed_slots,
            launcher=launcher, labels={9030: ["area:backend"]})
        persisted = await restarted.get(GithubWorkItem, item.id)
        assert (persisted.dispatch_status, persisted.dispatch_nonce, persisted.owner_slot_id, persisted.dispatched_at) == (
            "pending", None, None, None)
        assert reset.await_count == launcher.await_count == 0
        await dispatch_ready(restarted, refreshed_scope, refreshed_slots,
            launcher=launcher, labels={9030: ["area:backend"]})
        await restarted.refresh(persisted)
        assert persisted.dispatch_status == "dispatched" and persisted.first_brief_at is not None
    assert reset.await_count == launcher.await_count == 1


@pytest_asyncio.fixture
async def wal_dispatch_sessions(tmp_path):
    async with _wal_dispatch_sessions(tmp_path) as maker:
        yield maker


@asynccontextmanager
async def _wal_dispatch_sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'late-dispatch.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def pragmas(connection, _):
        cursor = connection.cursor()
        for pragma in ("journal_mode=WAL", "foreign_keys=ON", "busy_timeout=5000"):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_operator_abandon_survives_delayed_dispatch(tmp_path_factory):
    stage_rows = (
        'no_workspace',
        'auth_refusal',
        'authority_refusal',
        'brief',
        'post_brief_authority',
        'launch_result',
        'launch_error',
        'launch_value_error',
    )
    for stage in stage_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _wal_dispatch_sessions(tmp_path) as wal_dispatch_sessions:
                    await _check_operator_abandon_survives_delayed_dispatch(wal_dispatch_sessions, monkeypatch, stage)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {stage=}")
            raise


async def _check_operator_abandon_survives_delayed_dispatch(wal_dispatch_sessions, monkeypatch, stage):
    from app.services.factory_audit_service import derive_actor
    from app.services.github_workspace_service import GithubWorkspaceConfigError
    maker = wal_dispatch_sessions
    async with maker() as db:
        _, slots, scope = await _team(db)
        item = GithubWorkItem(scope_id=scope.id, issue_number=9040, issue_title="Cancelled", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="pending")
        db.add(item); await db.commit()
        item_id, scope_id, preset_id = item.id, scope.id, scope.preset_id
    reached, resume = asyncio.Event(), asyncio.Event()
    notice, brief, launcher = AsyncMock(), AsyncMock(), AsyncMock(return_value=SimpleNamespace(launch_id=None, items=[]))
    monkeypatch.setattr(github_dispatch_service, "_send_escalation_broadcast", notice)
    monkeypatch.setattr(github_dispatch_service, "store_assignment", brief)

    async def pause():
        reached.set()
        await asyncio.wait_for(resume.wait(), timeout=10)

    if stage == "no_workspace":
        async def no_workspace(*_args, **_kwargs):
            await pause()
            return None
        monkeypatch.setattr(github_workspace_service, "acquire", no_workspace)
    elif stage == "auth_refusal":
        async def auth_refusal(*_args, **_kwargs):
            await pause()
            raise GithubWorkspaceConfigError("Fixture refusal")
        monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", auth_refusal)
    elif stage in {"authority_refusal", "post_brief_authority"}:
        original, calls = github_dispatch_service._dispatch_authorized, 0
        async def authority_refusal(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:  # after the brief
                await pause()
                return stage == "post_brief_authority"
            return await original(*args, **kwargs)
        monkeypatch.setattr(github_dispatch_service, "_dispatch_authorized", authority_refusal)
    elif stage == "brief":
        async def delayed_brief(*_args, **_kwargs):
            await pause()
        brief.side_effect = delayed_brief
    else:
        async def delayed_launch(*_args, **_kwargs):
            await pause()
            if stage == "launch_error":
                raise RuntimeError("Fixture unknown outcome")
            if stage == "launch_value_error":
                raise ValueError("Fixture known refusal")
            return SimpleNamespace(launch_id=None, items=[])
        launcher.side_effect = delayed_launch

    async def dispatch():
        async with maker() as db:
            scope = await db.get(TeamGithubScope, scope_id)
            slots = list((await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == preset_id))).all())
            await dispatch_ready(db, scope, slots, launcher=launcher, labels={9040: ["area:backend"]})

    task = asyncio.create_task(dispatch())
    await asyncio.wait_for(reached.wait(), timeout=10)
    async with maker() as operator:
        current = await operator.get(GithubWorkItem, item_id)
        assert current.dispatch_status == "dispatched"
        await github_dispatch_service.abandon_by_operator(operator, current, "Stop this fixture",
            actor=derive_actor(actor_kind="operator"))
    resume.set()
    if stage == "launch_error":
        with pytest.raises(RuntimeError, match="unknown outcome"):
            await asyncio.wait_for(task, timeout=10)
    else:
        await asyncio.wait_for(task, timeout=10)
    async with maker() as db:
        current = await db.get(GithubWorkItem, item_id)
        assert current.dispatch_status == "escalated"
        assert current.escalation_reason == "abandoned_by_operator"
        scope = await db.get(TeamGithubScope, scope_id)
        slots = list((await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == preset_id))).all())
        await dispatch_ready(db, scope, slots, launcher=launcher, labels={9040: ["area:backend"]})
        if stage != "no_workspace":
            assert await db.scalar(select(func.count()).select_from(GithubWorkspace).where(
                GithubWorkspace.leased_item_id == item_id)) == 1
    assert launcher.await_count == (1 if stage.startswith("launch_") else 0)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("gate_rows", [
    pytest.param(('off',), id="autonomy-off"),
    pytest.param(('hold',), id="external-hold"),
    pytest.param(('scope',), id="scope-changed"),
    pytest.param(('owner', 'leader'), id="participant-changed"),
    pytest.param(('lease',), id="lease-changed"),
])
async def test_dispatch_rechecks_authority_after_brief(tmp_path_factory, gate_rows):
    for gate in gate_rows:
        try:
            tmp_path = tmp_path_factory.mktemp("case")
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_dispatch_rechecks_authority_after_brief(db, monkeypatch, tmp_path, gate)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {gate=}")
            raise


async def _check_dispatch_rechecks_authority_after_brief(db, monkeypatch, tmp_path, gate):
    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = True
    item = GithubWorkItem(scope_id=scope.id, issue_number=9050, issue_title="Paused after brief", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending")
    db.add(item); await db.commit()
    marker = tmp_path / "hold-after-brief.json"
    monkeypatch.setattr(settings, "github_coordination_hold_paths", [str(marker)])
    monkeypatch.setattr(settings, "github_recovery_only_attempt", "")

    async def changed_brief(*_args, **_kwargs):
        if gate == "off":
            preset.autonomy_enabled = False
        elif gate == "hold":
            marker.write_text("{}")
        elif gate == "scope":
            scope.enabled = False
        elif gate == "owner":
            slots[1].enabled = False
        elif gate == "leader":
            slots[0].enabled = False
        else:
            workspace = await github_workspace_service.get_leased_workspace(db, item.id)
            workspace.lease_token = "replacement-acquisition"
        await db.commit()

    brief, launcher = AsyncMock(side_effect=changed_brief), AsyncMock()
    monkeypatch.setattr(github_dispatch_service, "store_assignment", brief)
    await dispatch_ready(db, scope, slots, launcher=launcher,
        require_autonomy=True, labels={9050: ["area:backend"]})
    assert brief.await_count == 1 and launcher.await_count == 0
    assert item.dispatch_status == "dispatched"  # Delivery may have woken an existing harness.
    assert item.dispatch_nonce is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_queue_refusal_cannot_change_the_winning_owner(wal_dispatch_sessions, monkeypatch):
    maker = wal_dispatch_sessions
    async with maker() as db:
        preset, slots, scope = await _team(db)
        winner = await _slot(db, preset, 2, "Docs", area_labels=["area:docs"])
        item = GithubWorkItem(scope_id=scope.id, issue_number=9060, issue_title="One winner", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="pending")
        db.add(item); await db.commit()
        scope_id, preset_id, winner_owner = scope.id, scope.preset_id, winner.id
    reached, resume = asyncio.Event(), asyncio.Event()

    async def ambiguity(db, _slot):
        if db.info.get("stalled"):
            reached.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
            return "Fixture stale refusal"
        return None

    monkeypatch.setattr(github_dispatch_service, "_session_ambiguity_note", ambiguity)
    monkeypatch.setattr(github_dispatch_service, "store_assignment", AsyncMock())
    launcher = AsyncMock(return_value=SimpleNamespace(launch_id=None, items=[]))

    async def dispatch(stalled):
        async with maker() as db:
            db.info["stalled"] = stalled
            scope = await db.get(TeamGithubScope, scope_id)
            slots = list((await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == preset_id))).all())
            await dispatch_ready(db, scope, slots, launcher=launcher,
                labels={9060: ["area:backend"] if stalled else ["area:docs"]})

    stale = asyncio.create_task(dispatch(True))
    await asyncio.wait_for(reached.wait(), timeout=10)
    await dispatch(False)
    resume.set(); await asyncio.wait_for(stale, timeout=10)
    async with maker() as db:
        current = await db.scalar(select(GithubWorkItem))
        assert current.dispatch_status == "dispatched" and current.owner_slot_id == winner_owner
        assert current.pending_reason is None and current.dispatch_nonce is not None
    assert launcher.await_count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_handoff_acceptance_refuses_an_under_tier_target():
    change_rows = ('tier_before_acceptance', 'difficulty_after_check')
    for change in change_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_handoff_acceptance_refuses_an_under_tier_target(db, monkeypatch, change)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {change=}")
            raise


async def _check_handoff_acceptance_refuses_an_under_tier_target(db, monkeypatch, change):
    _, (owner, target), scope = await _team(db)
    owner_id, target_id = owner.id, target.id
    target.capability_tier = "medium"
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=9070, issue_title="Handoff", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched",
        owner_slot_id=owner_id, handoff_state="pending", handoff_target_slot_id=target_id,
        issue_difficulty="medium",
    )
    db.add(item)
    await db.flush()
    workspace = await _lease_for(db, scope, item, kind="dispatch", leased_owner_pid=4321)
    lease_token = workspace.lease_token
    if change == "tier_before_acceptance":
        target.capability_tier = "low"
        await db.commit()

    async def snapshot(*_args):
        if change == "difficulty_after_check":
            item.issue_difficulty = "high"
            await db.flush()
        return {}

    take_snapshot = AsyncMock(side_effect=snapshot)
    revoke = AsyncMock()
    identity = AsyncMock()
    monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", take_snapshot)
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    monkeypatch.setattr(github_workspace_service, "apply_slot_identity", identity)

    with pytest.raises(ResumeAttemptError) as refusal:
        await github_dispatch_service.accept_handoff(
            db, item, target_id, accepting_pane_pid=1234, accepting_pane_proc_start="1",
        )

    assert refusal.value.block_code == "handoff_target_below_difficulty"
    assert take_snapshot.await_count == (1 if change == "difficulty_after_check" else 0)
    revoke.assert_not_awaited()
    identity.assert_not_awaited()
    await db.refresh(item)
    await db.refresh(workspace)
    assert item.owner_slot_id == owner_id and item.handoff_state == "pending"
    assert item.handoff_target_slot_id == target_id
    assert workspace.lease_token == lease_token and workspace.leased_owner_pid == 4321


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_accept_handoff_refuses_a_target_with_other_work(db, monkeypatch):
    _, slots, scope = await _team(db)
    current = GithubWorkItem(scope_id=scope.id, issue_number=9070, issue_title="Legacy handoff", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=slots[0].id,
        handoff_state="pending", handoff_target_slot_id=slots[1].id)
    busy = GithubWorkItem(scope_id=scope.id, issue_number=9071, issue_title="Busy target", issue_url="v",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=slots[1].id)
    db.add_all([current, busy]); await db.flush()
    await _lease_for(db, scope, current)
    identity = AsyncMock()
    monkeypatch.setattr(github_workspace_service, "apply_slot_identity", identity)
    with pytest.raises(ValueError, match="other work"):
        await github_dispatch_service.accept_handoff(db, current, slots[1].id,
            accepting_pane_pid=1234, accepting_pane_proc_start="1")
    assert identity.await_count == 0
    assert current.owner_slot_id == slots[0].id and current.handoff_state == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_stale_release_reminder_reservation_does_not_block_later_lease(db, monkeypatch):
    from sqlalchemy.sql.dml import Update
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    first, stale = await _leased_item_for_reminder(
        db, scope, issue_number=971, dispatch_status="merged", owner_slot_id=slots[1].id)
    second, current = await _leased_item_for_reminder(
        db, scope, issue_number=972, dispatch_status="merged", owner_slot_id=slots[1].id)
    stale_id, current_id, first_id = stale.id, current.id, first.id
    execute = db.execute
    changed = False

    async def race(statement, *args, **kwargs):
        nonlocal changed
        if (not changed and isinstance(statement, Update)
            and statement.table.name == "github_workspaces"
            and "lease_release_reminder_count" in statement.compile().params):
            changed = True
            await execute(update(GithubWorkspace).where(GithubWorkspace.id == stale_id).values(
                leased_item_id=None, lease_token=None))
            await db.commit()
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", race)
    assert await github_dispatch_service.remind_held_leases(db, scope) == 1
    rows = (await db.scalars(select(GithubWorkspace).where(
        GithubWorkspace.id.in_([stale_id, current_id])).order_by(GithubWorkspace.id))).all()
    assert rows[0].lease_release_reminder_count == 0 and rows[0].leased_item_id is None
    assert rows[1].lease_release_reminder_count == 1
    assert (await db.get(GithubWorkItem, first_id)).dispatch_status == "merged"
    messages = (await db.scalars(select(MailMessage))).all()
    assert len(messages) == 1 and messages[0].payload["issue_number"] == 972


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_reminder_refuses_changed_team_grace(db, monkeypatch):
    from sqlalchemy.sql.dml import Update

    preset, slots, scope = await _team(db)
    preset.github_nudge_grace_seconds = 180
    await _create_registered_slot_member(db, slots[1])
    _, workspace = await _leased_item_for_reminder(
        db, scope, issue_number=973, dispatch_status="merged", owner_slot_id=slots[1].id)
    reminded_at = datetime.utcnow() - timedelta(seconds=300)
    workspace.lease_release_reminder_count = 1
    workspace.lease_release_reminded_at = reminded_at
    await db.commit()
    execute = db.execute
    preset_id = preset.id
    changed = False

    async def race(statement, *args, **kwargs):
        nonlocal changed
        if (not changed and isinstance(statement, Update)
                and statement.table.name == "github_workspaces"
                and "lease_release_reminder_count" in statement.compile().params):
            changed = True
            await execute(update(AgentTeamPreset).where(AgentTeamPreset.id == preset_id)
                          .values(github_nudge_grace_seconds=600).execution_options(synchronize_session=False))
            await db.commit()
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", race)
    assert await github_dispatch_service.remind_held_leases(db, scope) == 0
    await db.refresh(workspace)
    assert changed
    assert workspace.lease_release_reminder_count == 1
    assert workspace.lease_release_reminded_at == reminded_at
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_release_reminder_cap_audit_failure_rolls_back_mail_and_count(db, monkeypatch):
    from app.services import factory_audit_service as audit
    _, slots, scope = await _team(db)
    await _create_registered_slot_member(db, slots[1])
    _, workspace = await _leased_item_for_reminder(
        db, scope, issue_number=973, dispatch_status="merged", owner_slot_id=slots[1].id)
    workspace.lease_release_reminder_count = 3
    await db.commit()

    async def failed_audit(*args, **kwargs):
        raise RuntimeError("synthetic cap audit failure")

    monkeypatch.setattr(audit, "record_event", failed_audit)
    with pytest.raises(RuntimeError, match="synthetic cap audit failure"):
        await github_dispatch_service.remind_held_leases(db, scope)
    await db.refresh(workspace)
    assert workspace.lease_release_reminder_count == 3
    assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_new_lease_and_release_reset_the_reminder_budget(db):
    _, slots, scope = await _team(db)
    item, workspace = await _leased_item_for_reminder(
        db, scope, issue_number=974, dispatch_status="merged", owner_slot_id=slots[1].id)
    workspace.lease_release_reminder_count = 4
    workspace.lease_release_reminder_started_at = datetime.utcnow()
    await db.commit()
    released = github_workspace_service._released_values(datetime.utcnow())
    await db.execute(update(GithubWorkspace).where(GithubWorkspace.id == workspace.id).values(**released))
    await db.commit()
    await db.refresh(workspace)
    assert workspace.lease_release_reminder_count == 0
    assert workspace.lease_release_reminder_started_at is None
    # A new acquisition must also reset residual notification state.
    workspace.lease_release_reminder_count = 4
    workspace.lease_release_reminder_started_at = datetime.utcnow()
    await db.commit()
    acquired = await github_workspace_service.acquire(db, scope, item)
    assert acquired.id == workspace.id
    assert acquired.lease_release_reminder_count == 0
    assert acquired.lease_release_reminder_started_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((
        ('native', True),
        ('recent_mcp', True),
        ('provider_refusal', True),
    ), id="activity-accepted"),
    pytest.param((
        ('stale', False),
        ('future', False),
        ('observed_session', False),
        ('retired', False),
        ('closed', False),
        ('no_capability', False),
        ('wrong_provider', False),
        ('duplicate_binding', False),
        ('duplicate_native_identity', False),
        ('waiting_input', False),
        ('dead_process', False),
        ('binding_changed', False),
        ('native_timeout', False),
        ('native_future', False),
    ), id="activity-refused"),
])
async def test_leader_activity_requires_current_authenticated_bound_evidence(rows):
    for case, expected in rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_leader_activity_requires_current_authenticated_bound_evidence(db, monkeypatch, case, expected)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}, {expected=}")
            raise


async def _check_leader_activity_requires_current_authenticated_bound_evidence(db, monkeypatch, case, expected):
    from app.services import agent_activity_service as activity
    from app.utils import peer_process
    preset, slots, _scope = await _team(db)
    leader = slots[0]
    leader.launch_options = {'session_id': '12345678-1234-1234-1234-123456789abc'}
    member = await agent_mail_service.get_or_create_slot_member(db, leader)
    now = datetime.utcnow()
    binding = AgentPaneBinding(preset_id=preset.id, slot_id=leader.id,
                              pane_pid=9191, pane_proc_start='fixture-start')
    session = MailAgentSession(member_id=member.id, provider=leader.provider, source='mcp',
        session_key='ack-activity-fixture', team_preset_id=preset.id, team_slot_id=leader.id,
        capability_token_hash='synthetic-hash', bound_pane_pid=9191,
        bound_pane_proc_start='fixture-start', cwd='/tmp/ack-activity',
        last_seen_at=now)
    if case in {'native', 'stale', 'native_future'}:
        session.last_seen_at = now - timedelta(minutes=10)
    if case == 'recent_mcp':
        session.last_seen_at = now
    elif case == 'future':
        session.last_seen_at = now + timedelta(minutes=1)
    elif case == 'observed_session':
        session.source = 'observed'
        session.last_seen_at = now
    elif case == 'retired':
        db.add(MailPaneLifecycle(pane_pid=9191, pane_proc_start='fixture-start', retired_at=now))
    elif case == 'closed':
        session.closed_at = now
    elif case == 'no_capability':
        session.capability_token_hash = None
    elif case == 'wrong_provider':
        session.provider = 'claude-code'
    elif case == 'duplicate_binding':
        db.add(AgentPaneBinding(preset_id=preset.id, slot_id=leader.id,
                              pane_pid=9292, pane_proc_start='another-start'))
        db.add(MailAgentSession(member_id=member.id, provider=leader.provider, source='mcp',
            session_key='other-ack-fixture', team_preset_id=preset.id, team_slot_id=leader.id,
            capability_token_hash='synthetic-other', bound_pane_pid=9292,
            bound_pane_proc_start='another-start', cwd='/tmp/ack-activity', last_seen_at=now))
    elif case == 'duplicate_native_identity':
        slots[1].launch_options = dict(leader.launch_options)
    db.add_all([binding, session])
    await db.commit()
    state = 'working' if case in {'native', 'native_future'} else 'unknown'
    observed_at = now + timedelta(minutes=1) if case == 'native_future' else now - timedelta(minutes=15)
    observation = SimpleNamespace(state=state, observed_at=observed_at,
        waiting_input=(SimpleNamespace(reason='question') if case == 'waiting_input'
                       else SimpleNamespace(reason='provider_refusal') if case == 'provider_refusal' else None))
    monkeypatch.setattr(activity, '_observe', lambda *_args, **_kwargs: observation)
    monkeypatch.setattr(peer_process, 'pane_is_alive_strict', lambda *_args: case != 'dead_process')
    if case in {'waiting_input', 'provider_refusal'}:
        session.last_seen_at = now
        await db.commit()
    if case == 'binding_changed':
        async def changed(preset_id, key, read):
            assert preset_id == preset.id and key[0] == 'leader'
            binding.pane_proc_start = 'replaced-start'
            await db.commit()
            return read()
        monkeypatch.setattr(activity, '_bounded_native_read', changed)
    elif case == 'native_timeout':
        monkeypatch.setattr(activity, '_bounded_native_read', AsyncMock(side_effect=TimeoutError))
    fence = []
    result = await github_dispatch_service._leader_is_active(
        db, preset.id, member.id, leader.id, 300, fence=fence)
    assert result is expected
    if expected:
        assert fence
        assert await db.scalar(select(AgentTeamPreset.id).where(AgentTeamPreset.id == preset.id, *fence)) == preset.id
        # A retirement between observation and the write invalidates the same fence.
        db.add(MailPaneLifecycle(pane_pid=9191, pane_proc_start='fixture-start', retired_at=now))
        await db.flush()
        assert await db.scalar(select(AgentTeamPreset.id).where(AgentTeamPreset.id == preset.id, *fence)) is None


@pytest.mark.invariant
def test_ack_deadlines_apply_explicit_team_values_and_design_multiplier(monkeypatch):
    monkeypatch.setattr(settings, 'github_design_ack_multiplier', 4)
    preset = AgentTeamPreset(leader_ack_timeout_seconds=450, leader_ack_max_wait_seconds=2100)
    item = GithubWorkItem(issue_type='design')
    assert github_dispatch_service._ack_deadline_seconds(item, preset) == 1800
    assert github_dispatch_service._ack_deadline_seconds(item, preset, maximum=True) == 8400
    item.issue_type = 'code'
    assert github_dispatch_service._ack_deadline_seconds(item, preset) == 450
    assert github_dispatch_service._ack_deadline_seconds(item, preset, maximum=True) == 2100


def test_default_ack_guidance_explains_busy_leader_wait_without_approval():
    text = github_dispatch_service._leader_ack_instruction(None, None, before='implementation')
    assert 'finite' in text and 'activity' in text
    assert 'does not approve' in text


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_acknowledged_owner_contact_monitor_survives_unavailable_leader():
    leader_state_rows = ('unassigned', 'disabled')
    for leader_state in leader_state_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_acknowledged_owner_contact_monitor_survives_unavailable_leader(db, monkeypatch, leader_state)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {leader_state=}")
            raise


async def _check_acknowledged_owner_contact_monitor_survives_unavailable_leader(db, monkeypatch, leader_state):
    preset, slots, scope = await _team(db)
    if leader_state == 'unassigned':
        preset.leader_slot_id = None
    else:
        slots[0].enabled = False
    old = datetime.utcnow() - timedelta(minutes=16)
    item = GithubWorkItem(scope_id=scope.id, issue_number=843, issue_title='Owner health',
        issue_url='u', github_updated_at=old, dispatch_status='dispatched',
        first_brief_at=old,
        owner_slot_id=slots[1].id, dispatched_at=old, updated_at=old, ack_received_at=old)
    db.add(item)
    await db.commit()
    workspace = await _lease_for(db, scope, item, lease_last_owner_contact_at=old)
    async def renew(_db, _scope, _item, leased):
        leased.lease_last_owner_contact_at = datetime.utcnow()
        await _db.flush()
        return True
    monkeypatch.setattr('app.services.native_owner_contact.renew_native_owner_contact', renew)
    monkeypatch.setattr(github_dispatch_service, '_brief_delivered', AsyncMock(return_value=True))
    monkeypatch.setattr(github_dispatch_service, '_leader_is_active',
        AsyncMock(side_effect=AssertionError('Acknowledged owner health does not observe Leader activity')))
    await github_dispatch_service.monitor_dispatched(db, scope, slots,
        wake_state_by_slot={slot.id: 'wakeable' for slot in slots if slot.enabled})
    await db.refresh(workspace)
    await db.refresh(item)
    assert workspace.lease_last_owner_contact_at > old
    assert item.dispatch_status == 'dispatched' and item.escalation_reason is None
    assert item.ack_received_at == old and item.last_nudge_at is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((
        ({}, 788),
        ({790: ['priority:0', 'priority:01', 'priority:-1', 'priority:10000', 'Priority:1']}, 788),
    ), id="default-order"),
    pytest.param((
        ({790: ['priority:8'], 789: ['priority:1']}, 789),
        ({790: ['priority:3', 'priority:1'], 789: ['priority:2']}, 790),
    ), id="higher-priority"),
    pytest.param((({790: ['priority:2'], 789: ['priority:2']}, 789),), id="equal-priority"),
])
async def test_priority_selects_actual_launch_over_newest_first_creation(rows):
    for priorities, expected in rows:
        try:
            async with _database() as db:
                await _check_priority_selects_actual_launch_over_newest_first_creation(db, priorities, expected)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {priorities=}, {expected=}")
            raise


async def _check_priority_selects_actual_launch_over_newest_first_creation(db, priorities, expected):
    _, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 1
    items = []
    for index, number in enumerate((790, 789, 788)):
        item = GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title=f"Work {number}",
            issue_url=f"https://github.com/o/r/issues/{number}", github_updated_at=datetime.utcnow(),
            dispatch_status="pending", created_at=datetime(2026, 11, 1) + timedelta(seconds=index))
        db.add(item)
        items.append(item)
    await db.commit()
    launched = []

    async def launcher(_db, _preset_id, request):
        launched.append(request.slot_ids)
        return SimpleNamespace(launch_id=101)

    labels = {number: [scope.dispatch_label, "area:backend", *priorities.get(number, [])]
              for number in (790, 789, 788)}
    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels=labels,
        details={number: {"body": "Approved ready work"} for number in labels})
    for item in items:
        await db.refresh(item)
    assert [item.issue_number for item in items if item.dispatch_status == "dispatched"] == [expected]
    assert len(launched) == 1
    assert all(item.pending_reason == "queued_slot_busy" for item in items if item.issue_number != expected)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_priority_busy_top_candidate_preserves_other_area_progress(db, monkeypatch):
    preset, slots, scope = await _team(db)
    frontend = AgentTeamSlot(preset_id=preset.id, position=2, display_name="Frontend", provider="codex-cli",
        repo_id="r", repo_path="/tmp/r", repo_name="r", enabled=True, area_labels=["area:frontend"])
    db.add(frontend)
    await db.flush()
    slots.append(frontend)
    busy = GithubWorkItem(scope_id=scope.id, issue_number=780, issue_title="Busy backend", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=slots[1].id)
    lower = GithubWorkItem(scope_id=scope.id, issue_number=790, issue_title="Free frontend", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending")
    higher = GithubWorkItem(scope_id=scope.id, issue_number=788, issue_title="Queued backend", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending")
    db.add_all([busy, lower, higher])
    await db.commit()
    launches, routing_order = [], []
    original_route = github_dispatch_service.route_item

    async def route(*args, **kwargs):
        routing_order.append(args[1].issue_number)
        return await original_route(*args, **kwargs)

    monkeypatch.setattr(github_dispatch_service, "route_item", route)

    async def launcher(_db, _preset_id, request):
        launches.extend(request.slot_ids)
        return SimpleNamespace(launch_id=102)

    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels={788: ["area:backend", "priority:1"], 790: ["area:frontend", "priority:2"]})
    await db.refresh(higher)
    await db.refresh(lower)
    assert higher.dispatch_status == "pending" and higher.pending_reason == "queued_slot_busy"
    assert lower.dispatch_status == "dispatched" and launches == [frontend.id]
    assert routing_order == [788, 790]
    assert busy.dispatch_status == "dispatched" and busy.owner_slot_id == slots[1].id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_priority_current_poll_removes_stale_stored_priority_before_launch(db):
    _, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 1
    items = []
    for number, priority in ((790, 1), (788, None)):
        item = GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="Work", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="pending")
        item.dispatch_priority = priority
        db.add(item)
        items.append(item)
    await db.commit()

    async def launcher(*_args):
        return SimpleNamespace(launch_id=103)

    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels={790: ["area:backend"], 788: ["area:backend"]})
    for item in items:
        await db.refresh(item)
    assert [item.issue_number for item in items if item.dispatch_status == "dispatched"] == [788]
    assert items[0].dispatch_priority is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_priority_selects_owner_before_repository_capacity_is_consumed(db):
    preset, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 1
    frontend = AgentTeamSlot(preset_id=preset.id, position=2, display_name="Frontend", provider="codex-cli",
        repo_id="r", repo_path="/tmp/r", repo_name="r", enabled=True, area_labels=["area:frontend"])
    db.add(frontend)
    await db.flush()
    slots.append(frontend)
    for number in (790, 788):
        db.add(GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="Ready", issue_url="u",
            github_updated_at=datetime.utcnow(), dispatch_status="pending"))
    await db.commit()
    launches = []

    async def launcher(_db, _preset_id, request):
        launches.extend(request.slot_ids)
        return SimpleNamespace(launch_id=104)

    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels={790: ["area:frontend", "priority:2"], 788: ["area:backend", "priority:1"]})
    items = (await db.scalars(select(GithubWorkItem).order_by(GithubWorkItem.issue_number))).all()
    assert launches == [slots[1].id]
    assert items[0].dispatch_status == "dispatched"
    assert items[1].dispatch_status == "pending" and items[1].pending_reason == "queued_repo_cap"


async def _slot(db, preset, position, name, **values):
    slot = AgentTeamSlot(
        preset_id=preset.id, position=position, display_name=name, provider="codex-cli",
        repo_id="r", repo_path="/tmp/r", repo_name="r", launch_mode="plain", launch_options={},
        enabled=True, **values,
    )
    db.add(slot)
    await db.commit()
    return slot


async def _pending_item(db, scope, number):
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=number, issue_title="x", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="pending",
    )
    db.add(item)
    await db.commit()
    return item


class _Launched:
    launch_id = 7


async def _never_launch(db_, preset_id, request):
    raise AssertionError("an item without an eligible owner must not launch")


async def _launch_ok(db_, preset_id, request):
    return _Launched()


async def _exercise_route_skips_a_leader_that_carries_the_matching_area_label(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots
    architect.area_labels = ["area:ops"]
    await db.commit()
    item = await _pending_item(db, scope, 40)
    leader_id = preset.leader_slot_id
    assert await github_dispatch_service.route_item(
        db, item, slots, ["area:ops"], leader_slot_id=leader_id) == (None, "no_eligible_owner")
    backend.area_labels = ["area:backend", "area:ops"]
    await db.commit()
    assert await github_dispatch_service.route_item(
        db, item, slots, ["area:ops"], leader_slot_id=leader_id) == (backend.id, "label")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_routing_excludes_coordinators_with_or_without_a_leader():
    await _exercise_route_never_chooses_a_coordinator_role_slot()
    async with _database() as db:
        await _exercise_route_without_a_named_leader_still_never_chooses_a_coordinator(db)


async def _exercise_route_never_chooses_a_coordinator_role_slot():
    role_rows = ('coordinator', 'Coordinator')
    for role in role_rows:
        try:
            async with _database() as db:
                preset, slots, scope = await _team(db)
                architect, backend = slots
                coordinator = await _slot(db, preset, 2, "Second coordinator", role=role, area_labels=["area:x"],
                                          expertise="coordination")
                item = await _pending_item(db, scope, 41)
                slots = [architect, backend, coordinator]
                assert await github_dispatch_service.route_item(
                    db, item, slots, ["area:x"], leader_slot_id=preset.leader_slot_id) == (None, "no_eligible_owner")
                builder = await _slot(db, preset, 3, "Builder", area_labels=["area:x"])
                assert await github_dispatch_service.route_item(
                    db, item, [*slots, builder], ["area:x"], leader_slot_id=preset.leader_slot_id) == (builder.id, "label")
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {role=}")
            raise


async def _exercise_route_without_a_named_leader_still_never_chooses_a_coordinator(db):
    preset, slots, scope = await _team(db)
    coordinator = await _slot(db, preset, 2, "Coordinator", role="coordinator", area_labels=["area:x"])
    item = await _pending_item(db, scope, 42)
    assert await github_dispatch_service.route_item(
        db, item, [coordinator], ["area:x"], leader_slot_id=None) == (None, "no_eligible_owner")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_classifier_is_offered_no_leader_or_coordinator(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots
    coordinator = await _slot(db, preset, 2, "Coordinator", role="coordinator", expertise="coordination")
    item = await _pending_item(db, scope, 43)
    offered = []

    async def classify(it, candidates):
        offered.extend(slot.id for slot in candidates)
        return backend.id

    owner_id, method = await github_dispatch_service.route_item(
        db, item, [architect, backend, coordinator], ["no-area"], classify=classify,
        leader_slot_id=preset.leader_slot_id)
    assert offered == [backend.id]
    assert (owner_id, method) == (backend.id, "classified")
    only_leader = []

    async def classify_leader_only(it, candidates):
        only_leader.append(candidates)
        return None

    assert await github_dispatch_service.route_item(
        db, item, [architect, coordinator], ["no-area"], classify=classify_leader_only,
        leader_slot_id=preset.leader_slot_id) == (None, "no_eligible_owner")
    assert only_leader == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_route_keeps_label_order_and_ignores_disabled_slots(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots
    second = await _slot(db, preset, 2, "Second backend", area_labels=["area:backend"])
    item = await _pending_item(db, scope, 44)
    leader_id = preset.leader_slot_id
    assert await github_dispatch_service.route_item(
        db, item, [architect, backend, second], ["area:backend"], leader_slot_id=leader_id) == (backend.id, "label")
    backend.enabled = False
    await db.commit()
    assert await github_dispatch_service.route_item(
        db, item, [architect, backend, second], ["area:backend"], leader_slot_id=leader_id) == (second.id, "label")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_difficulty_labels_filter_area_and_classifier_candidates(db):
    preset, slots, scope = await _team(db)
    _, low = slots
    low.capability_tier = "low"
    high = await _slot(db, preset, 2, "High default", area_labels=["area:backend"], expertise="backend")
    item = await _pending_item(db, scope, 45)
    candidates = [*slots, high]
    route = github_dispatch_service.route_item
    leader_id = preset.leader_slot_id
    assert await route(db, item, candidates, ["area:backend", "difficulty:low", "difficulty:high"],
                       leader_slot_id=leader_id) == (high.id, "label")
    assert await route(db, item, candidates, ["area:backend", "Difficulty:high"],
                       leader_slot_id=leader_id) == (low.id, "label")
    assert await route(db, item, candidates, ["area:backend", "difficulty:low"],
                       leader_slot_id=leader_id) == (low.id, "label")

    async def classify(_item, offered):
        assert [slot.id for slot in offered] == [high.id]
        return low.id

    assert await route(db, item, candidates, ["difficulty:medium"], classify=classify,
                       leader_slot_id=leader_id) == (None, "difficulty_above_tier")
    low.expertise = None
    assert await route(db, item, candidates, ["difficulty:medium"], classify=classify,
                       leader_slot_id=leader_id) == (None, "difficulty_above_tier")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_records_difficulty_refusal_before_acquiring_a_workspace(db, monkeypatch):
    _preset, slots, scope = await _team(db)
    slots[1].capability_tier = "low"
    item = await _pending_item(db, scope, 45)
    labels = ["area:backend", "difficulty:medium"]
    acquire = AsyncMock(side_effect=AssertionError("a blocked issue must not acquire a workspace"))
    monkeypatch.setattr(github_workspace_service, "acquire", acquire)
    await dispatch_ready(
        db, scope, slots, client=_LabelsClient(labels), launcher=_never_launch, labels={45: labels})
    await db.refresh(item)
    assert item.dispatch_status == "pending" and item.pending_reason == "difficulty_above_tier"
    assert item.issue_difficulty == "medium" and item.owner_slot_id is None
    acquire.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_untiered_slot_launches_a_high_difficulty_issue(db):
    _, slots, scope = await _team(db)
    owner = slots[1]
    assert owner.capability_tier is None
    item = await _pending_item(db, scope, 45)
    launcher = AsyncMock(side_effect=_launch_ok)
    labels = ["area:backend", "difficulty:high"]

    await dispatch_ready(
        db, scope, slots, client=_LabelsClient(labels), launcher=launcher,
        labels={45: labels},
    )

    launcher.assert_awaited_once()
    await db.refresh(item)
    assert item.issue_difficulty == "high" and item.owner_slot_id == owner.id
    assert item.dispatch_status == "dispatched" and item.pending_reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claim_boundary_refuses_a_prepared_owner_below_the_difficulty(db):
    _preset, slots, scope = await _team(db)
    owner = slots[1]
    owner.capability_tier = "medium"
    item = await _pending_item(db, scope, 45)
    item.issue_difficulty = "high"
    await github_dispatch_service.prepare_attempt(db, item, owner_slot_id=owner.id, routing_method="label",
                                                  base_ref="origin/master")
    claimed = await claim_start(
        db, scope, item, owner_slot_id=owner.id, routing_method="label", require_autonomy=False)
    assert not claimed and item.dispatch_status == "pending"
    assert item.pending_reason == "difficulty_above_tier" and item.dispatch_nonce


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_difficulty_is_rechecked_at_the_final_start_fence():
    change_rows = ('tier_after_last_read', 'difficulty_after_brief')
    for change in change_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_difficulty_is_rechecked_at_the_final_start_fence(db, monkeypatch, change)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {change=}")
            raise


async def _check_difficulty_is_rechecked_at_the_final_start_fence(db, monkeypatch, change):
    _preset, slots, scope = await _team(db)
    owner = slots[1]
    owner.capability_tier = "medium"
    item = await _pending_item(db, scope, 45)
    dispatch = github_dispatch_service
    authorized = dispatch._dispatch_authorized

    async def change_tier_after_read(db_, scope_, **kwargs):
        allowed = await authorized(db_, scope_, **kwargs)
        if change == "tier_after_last_read" and kwargs.get("owner_slot_id") == owner.id:
            owner.capability_tier = "low"
            await db_.flush()
        return allowed

    async def change_difficulty_after_brief(db_, item_, **_kwargs):
        item_.issue_difficulty = "high"
        await db_.flush()

    brief = AsyncMock(side_effect=change_difficulty_after_brief if change == "difficulty_after_brief" else None)
    monkeypatch.setattr(dispatch, "_dispatch_authorized", change_tier_after_read)
    monkeypatch.setattr(dispatch, "store_assignment", brief)
    labels = ["area:backend", "difficulty:medium"]
    await dispatch_ready(db, scope, slots, client=_LabelsClient(labels), launcher=_never_launch, labels={45: labels})
    await db.refresh(item)
    assert item.pending_reason == "difficulty_above_tier" and item.dispatch_nonce
    assert item.dispatch_status == "dispatched" and brief.await_count == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_item_without_an_area_label_stays_pending_and_never_goes_to_the_leader(db):
    preset, slots, scope = await _team(db)
    item = await _pending_item(db, scope, 45)
    await dispatch_ready(
        db, scope, slots, client=_LabelsClient([]), launcher=_never_launch, labels={45: []})
    await db.refresh(item)
    assert item.dispatch_status == "pending"
    assert item.pending_reason == "no_eligible_owner"
    assert item.owner_slot_id is None and item.escalation_reason is None
    assert item.status_note and "owner" in item.status_note.lower()
    leased = (await db.execute(
        select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))).first()
    assert leased is None
    assert item.owner_slot_id != preset.leader_slot_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pending_item_becomes_dispatchable_when_an_eligible_slot_appears(db):
    preset, slots, scope = await _team(db)
    item = await _pending_item(db, scope, 46)
    labels = {46: ["area:docs"]}
    await dispatch_ready(
        db, scope, slots, client=_LabelsClient(["area:docs"]), launcher=_never_launch, labels=labels)
    await db.refresh(item)
    assert (item.dispatch_status, item.pending_reason) == ("pending", "no_eligible_owner")
    docs = await _slot(db, preset, 2, "Docs", area_labels=["area:docs"])
    await dispatch_ready(
        db, scope, [*slots, docs], client=_LabelsClient(["area:docs"]), launcher=_launch_ok,
        labels=labels)
    await db.refresh(item)
    assert item.dispatch_status == "dispatched" and item.owner_slot_id == docs.id
    assert item.routing_method == "label" and item.pending_reason is None
    assert item.owner_slot_id != preset.leader_slot_id


async def _exercise_a_team_with_only_a_leader_keeps_every_item_pending(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots
    backend.enabled = False
    architect.area_labels = ["area:backend"]
    await db.commit()
    item = await _pending_item(db, scope, 47)
    await dispatch_ready(
        db, scope, slots, client=_LabelsClient(["area:backend"]), launcher=_never_launch,
        labels={47: ["area:backend"]})
    await db.refresh(item)
    assert (item.dispatch_status, item.pending_reason, item.owner_slot_id) == ("pending", "no_eligible_owner", None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claim_boundary_refuses_a_leader_or_coordinator_owner():
    who_rows = ('leader', 'coordinator')
    for who in who_rows:
        try:
            async with _database() as db:
                preset, slots, scope = await _team(db)
                architect, backend = slots
                owner = architect if who == "leader" else await _slot(db, preset, 2, "Coordinator", role="coordinator")
                item = await _pending_item(db, scope, 48)
                claimed = await claim_start(
                    db, scope, item, owner_slot_id=owner.id, routing_method="label", require_autonomy=False)
                await db.refresh(item)
                assert claimed is False
                assert (item.dispatch_status, item.pending_reason) == ("pending", "no_eligible_owner")
                assert item.owner_slot_id is None and item.dispatched_at is None and item.status_note
                leased = (await db.execute(
                    select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item.id))).first()
                assert leased is None
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {who=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claim_boundary_still_accepts_an_eligible_owner(db):
    preset, slots, scope = await _team(db)
    architect, backend = slots
    item = await _pending_item(db, scope, 49)
    claimed = await claim_start(
        db, scope, item, owner_slot_id=backend.id, routing_method="label", require_autonomy=False)
    await db.refresh(item)
    assert claimed is True and item.dispatch_status == "dispatched" and item.owner_slot_id == backend.id


@pytest.mark.asyncio
async def test_no_eligible_owner_reason_and_note_reach_the_queue_projection(db):
    from tests.agent_teams.test_dispatch_state_namespaces import PENDING_REASONS
    from app.services.github_work_item_projection import _work_item_response
    preset, slots, scope = await _team(db)
    item = await _pending_item(db, scope, 50)
    await dispatch_ready(
        db, scope, slots, client=_LabelsClient([]), launcher=_never_launch, labels={50: []})
    await db.refresh(item)
    projected = _work_item_response(item, scope)
    assert projected.dispatch_status == "pending"
    assert projected.pending_reason == "no_eligible_owner"
    assert projected.pending_reason in PENDING_REASONS
    assert projected.owner_slot_id is None
    assert projected.status_note and "No eligible owner" in projected.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_owner_made_ineligible_after_the_claim_never_launches():
    who_rows = ('coordinator', 'leader')
    when_rows = ('workspace', 'brief', 'late_read')
    for who in who_rows:
        for when in when_rows:
            try:
                with pytest.MonkeyPatch.context() as monkeypatch:
                    async with _database() as db:
                        await _check_owner_made_ineligible_after_the_claim_never_launches(db, monkeypatch, who, when)
            except (Exception, pytest.fail.Exception) as error:
                error.add_note(f"Case parameters {who=}, {when=}")
                raise


async def _check_owner_made_ineligible_after_the_claim_never_launches(db, monkeypatch, who, when):
    from app.models.schemas import AgentTeamSlotUpdate
    from app.services.agent_team_service import agent_team_service
    preset, slots, scope = await _team(db)
    backend = slots[1]
    item = await _pending_item(db, scope, 9101)

    async def make_ineligible(*_args, **_kwargs):
        if who == "coordinator":
            await agent_team_service.update_slot(db, backend.id, AgentTeamSlotUpdate(role="coordinator"))
        else:
            # set_leader refuses while the team is dispatching, so this isolated fixture edits the preset row.
            preset.leader_slot_id = backend.id
            await db.commit()

    brief = AsyncMock(side_effect=make_ineligible if when == "brief" else None)
    launcher = AsyncMock(return_value=_Launched())
    if when != "workspace":
        monkeypatch.setattr(github_dispatch_service, "store_assignment", brief)
    if when == "workspace":
        monkeypatch.setattr(github_workspace_service, "configure_dispatch_worktree", make_ineligible)
    if when == "late_read":
        original = github_dispatch_service._dispatch_authorized

        async def authorized(*args, **kwargs):
            allowed = await original(*args, **kwargs)
            if kwargs.get("owner_slot_id") is not None:
                await make_ineligible()
            return allowed

        monkeypatch.setattr(github_dispatch_service, "_dispatch_authorized", authorized)
    await dispatch_ready(db, scope, slots, launcher=launcher, labels={9101: ["area:backend"]})
    await db.refresh(item)
    assert launcher.await_count == 0, "an owner made ineligible after the claim must not be launched"
    assert item.launch_id is None
    assert brief.await_count == (0 if when == "workspace" else 1) and item.first_brief_at is None
    # A delivered brief may already have woken a harness, so that start is kept, as for the other late gates.
    assert item.dispatch_status == ("pending" if when == "workspace" else "dispatched")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_harmless_role_change_after_the_claim_still_launches(db, monkeypatch):
    from app.models.schemas import AgentTeamSlotUpdate
    from app.services.agent_team_service import agent_team_service
    preset, slots, scope = await _team(db)
    item = await _pending_item(db, scope, 9102)

    async def change_role(*_args, **_kwargs):
        await agent_team_service.update_slot(db, slots[1].id, AgentTeamSlotUpdate(role="builder"))

    monkeypatch.setattr(github_dispatch_service, "store_assignment", AsyncMock(side_effect=change_role))
    launcher = AsyncMock(return_value=_Launched())
    await dispatch_ready(
        db, scope, slots, launcher=launcher, labels={9102: ["area:backend"]})
    await db.refresh(item)
    assert launcher.await_count == 1 and item.dispatch_status == "dispatched"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    pytest.param((
        (None, False, True),
        ('', False, True),
        ('builder', False, True),
        ('coordinators', False, True),
    ), id="eligible-owner"),
    pytest.param((
        ('coordinator', False, False),
        ('Coordinator', False, False),
        ('  CoOrDiNaToR \t', False, False),
    ), id="coordinator-refused"),
    pytest.param((('builder', True, False),), id="leader-refused"),
])
async def test_late_authority_read_refuses_an_ineligible_owner(rows):
    for role, leader, expected in rows:
        try:
            async with _database() as db:
                preset, slots, scope = await _team(db)
                backend = slots[1]
                backend.role = role
                if leader:
                    preset.leader_slot_id = backend.id
                await db.commit()
                assert await github_dispatch_service._dispatch_authorized(
                    db, scope, require_autonomy=False, owner_slot_id=backend.id) is expected
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {role=}, {leader=}, {expected=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("role_rows", [
    pytest.param((
        None,
        '',
        ' ',
        'builder',
        'coordinators',
        'xcoordinator',
        'Leader',
    ), id="eligible-role"),
    pytest.param((
        'coordinator',
        'Coordinator',
        '  CoOrDiNaToR  ',
        '\tcoordinator\n',
        'coordinator\r',
    ), id="coordinator-refused"),
])
async def test_final_authority_condition_agrees_with_the_python_eligibility_rule(role_rows):
    for role in role_rows:
        try:
            async with _database() as db:
                from app.services.github_dispatch_service import _eligible_owner_condition, _ineligible_owner
                preset, slots, scope = await _team(db)
                slot = await _slot(db, preset, 5, "Subject", role=role)
                in_sql = await db.scalar(
                    select(AgentTeamSlot.id).where(AgentTeamSlot.id == slot.id, _eligible_owner_condition(preset.id)))
                assert (in_sql is not None) is (not _ineligible_owner(slot, preset.leader_slot_id))
                # The current Leader is excluded by id in both.
                leader_in_sql = await db.scalar(select(AgentTeamSlot.id).where(
                    AgentTeamSlot.id == preset.leader_slot_id, _eligible_owner_condition(preset.id)))
                assert leader_in_sql is None
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {role=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_claim_refuses_a_padded_mixed_case_role_set_after_routing():
    role_rows = ('  CoOrDiNaToR  ', '\tcoordinator\n')
    for role in role_rows:
        try:
            async with _database() as db:
                preset, slots, scope = await _team(db)
                item = await _pending_item(db, scope, 9103)
                owner, method = await github_dispatch_service.route_item(
                    db, item, slots, ["area:backend"], leader_slot_id=preset.leader_slot_id)
                slots[1].role = role
                await db.commit()
                assert not await claim_start(
                    db, scope, item, owner_slot_id=owner, routing_method=method, require_autonomy=False)
                await db.refresh(item)
                assert item.pending_reason == "no_eligible_owner" and item.owner_slot_id is None
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {role=}")
            raise


# ---- #1081: a slot that frees during a poll's walk goes to the top-ranked waiting item, not the next one checked ----

def _ranked_item(scope, number, priority, created_at=datetime(2026, 11, 17, 10, 11, 29)):
    return GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title=f"Work {number}",
        issue_url=f"https://github.com/o/r/issues/{number}", github_updated_at=datetime.utcnow(),
        dispatch_status="pending", dispatch_priority=priority, created_at=created_at)


def _slot_frees_after(monkeypatch, busy_checks):
    """The slot reads busy for the first `busy_checks` checks of the walk, then its last item releases it."""
    original = github_dispatch_service.slot_is_busy
    state = {"checks": 0}

    async def slot_is_busy(db, slot_id, **kwargs):
        state["checks"] += 1
        return True if state["checks"] <= busy_checks else await original(db, slot_id, **kwargs)

    monkeypatch.setattr(github_dispatch_service, "slot_is_busy", slot_is_busy)
    return state


async def _poll(db, scope, slots, labels, launched):
    async def launcher(_db, _preset_id, request):
        launched.append(request.slot_ids)
        return SimpleNamespace(launch_id=1081)

    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels=labels, details={number: {"body": "Approved ready work"} for number in labels})


async def _dispatched(db, scope):
    rows = (await db.execute(select(GithubWorkItem).where(
        GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "dispatched"))).scalars().all()
    return sorted(row.issue_number for row in rows)


@pytest.mark.parametrize(
    ("busy_positions", "ambiguous_first", "lost_position", "free_after_queue", "expected_position"),
    [
        pytest.param((), False, None, None, 0, id="selects-first-free"),
        pytest.param((0,), False, None, None, 1, id="first-busy"),
        pytest.param((), True, None, None, 1, id="first-ambiguous"),
        pytest.param((0, 1), False, None, 0, 0, id="both-busy-first-frees"),
        pytest.param((0, 1), False, None, 1, 1, id="both-busy-second-frees"),
        pytest.param((1,), False, 0, None, None, id="first-lost-session-second-busy"),
        pytest.param((), True, 1, None, None, id="first-ambiguous-second-lost-session"),
    ],
)
@pytest.mark.asyncio
async def test_shared_area_dispatch_chooses_first_available_slot(
    db, monkeypatch, busy_positions, ambiguous_first, lost_position, free_after_queue, expected_position,
):
    preset, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 3
    owners = [slots[1], await _slot(db, preset, 2, "Second backend", area_labels=["area:backend"])]
    busy_items = {}
    for position in busy_positions:
        busy = _ranked_item(scope, 920 + position, 1)
        busy.dispatch_status = "dispatched"
        busy.owner_slot_id = owners[position].id
        busy_items[position] = busy
        db.add(busy)

    panes = []
    if ambiguous_first:
        first = owners[0]
        await _seed_observed_panes(db, preset, first, [("%1", "w:0.1"), ("%2", "w:0.2")])
        panes = [
            _pane(pane_id="%1", target="w:0.1", cwd=first.repo_path),
            _pane(pane_id="%2", target="w:0.2", cwd=first.repo_path),
        ]
    if lost_position is not None:
        lost_owner = owners[lost_position]
        lost_owner.repo_path = "/tmp/r-lost"
        await _seed_observed_panes(db, preset, lost_owner, [("%3", "w:0.3")])
    monkeypatch.setattr("app.services.agent_mail_service.discover_agent_sessions", lambda: panes)

    item = _ranked_item(scope, 922, 1)
    db.add(item)
    labels = {922: [scope.dispatch_label, "area:backend", "priority:1"]}
    if lost_position is not None:
        follower = _ranked_item(scope, 923, 2)
        db.add(follower)
        labels[923] = [scope.dispatch_label, "area:backend", "priority:2"]
    await db.commit()
    launched = []
    await _poll(db, scope, [slots[0], *reversed(owners)], labels, launched)

    if expected_position is None:
        await db.refresh(item)
        await db.refresh(follower)
        assert launched == []
        for waiting in (item, follower):
            assert waiting.dispatch_status == "pending"
            assert waiting.pending_reason == "queued_ambiguous_sessions"
            assert waiting.dispatch_nonce is None
            assert not await db.scalar(select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == waiting.id))
        if not ambiguous_first:
            assert item.status_note and "unverified" in item.status_note
        return

    if free_after_queue is not None:
        await db.refresh(item)
        assert item.dispatch_status == "pending"
        assert item.pending_reason == "queued_slot_busy"
        assert item.dispatch_nonce is None
        assert launched == []
        busy_items[free_after_queue].dispatch_status = "merged"
        await db.commit()
        await _poll(db, scope, [slots[0], *owners], labels, launched)

    await db.refresh(item)
    expected = owners[expected_position]
    assert launched == [[expected.id]]
    assert (item.dispatch_status, item.owner_slot_id, item.routing_method) == ("dispatched", expected.id, "label")
    assert item.status_note and expected.display_name in item.status_note
    assert "available slot matching" in item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_slot_that_frees_mid_poll_is_not_taken_by_a_lower_ranked_item(db, monkeypatch):
    _, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 3
    db.add_all([_ranked_item(scope, 901, 1), _ranked_item(scope, 902, 2), _ranked_item(scope, 903, 3)])
    await db.commit()
    labels = {n: [scope.dispatch_label, "area:backend", f"priority:{n - 900}"] for n in (901, 902, 903)}
    launched = []
    _slot_frees_after(monkeypatch, busy_checks=1)  # busy when the top item is checked, free right after
    await _poll(db, scope, slots, labels, launched)
    assert await _dispatched(db, scope) == [] and launched == []
    await _poll(db, scope, slots, labels, launched)  # the next poll: the freed slot goes to the top-ranked item
    assert await _dispatched(db, scope) == [901]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_later_admitted_higher_number_never_jumps_the_lane_when_the_slot_frees(db, monkeypatch):
    _, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 3
    db.add_all([_ranked_item(scope, 1050, 11), _ranked_item(scope, 1052, 13), _ranked_item(scope, 1058, 30),
                _ranked_item(scope, 1071, 38, created_at=datetime(2026, 11, 17, 10, 26, 29))])
    await db.commit()
    priorities = {1050: 11, 1052: 13, 1058: 30, 1071: 38}
    labels = {n: [scope.dispatch_label, "area:backend", f"priority:{p}"] for n, p in priorities.items()}
    launched = []
    slot = _slot_frees_after(monkeypatch, busy_checks=3)  # the live shape: the release lands after the earlier batch
    await _poll(db, scope, slots, labels, launched)
    assert 1071 not in await _dispatched(db, scope)
    slot["checks"] = 3  # the release has happened: every later check reads the slot as it really is
    await _poll(db, scope, slots, labels, launched)
    assert await _dispatched(db, scope) == [1050]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_another_lane_still_dispatches_while_a_busy_lane_waits(db, monkeypatch):
    preset, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 3
    frontend = AgentTeamSlot(preset_id=preset.id, position=2, display_name="Frontend", provider="codex-cli",
        repo_id="r", repo_path="/tmp/r", repo_name="r", enabled=True, area_labels=["area:frontend"])
    db.add(frontend)
    await db.flush()
    slots.append(frontend)
    db.add_all([_ranked_item(scope, 901, 1), _ranked_item(scope, 902, 2), _ranked_item(scope, 903, 3)])
    await db.commit()
    labels = {901: [scope.dispatch_label, "area:backend", "priority:1"],
              902: [scope.dispatch_label, "area:backend", "priority:2"],
              903: [scope.dispatch_label, "area:frontend", "priority:3"]}
    launched = []
    _slot_frees_after(monkeypatch, busy_checks=1)
    await _poll(db, scope, slots, labels, launched)
    assert await _dispatched(db, scope) == [903] and launched == [[frontend.id]]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_prepared_item_that_holds_the_slot_still_starts_after_a_higher_item_found_it_busy(db):
    _, slots, scope = await _team(db)
    scope.max_concurrent_dispatched = 3
    owner = slots[1]
    prepared = _ranked_item(scope, 905, 9)
    db.add_all([_ranked_item(scope, 904, 1), prepared])
    await db.flush()
    await github_workspace_service.acquire(db, scope, prepared)
    await github_dispatch_service.prepare_attempt(db, prepared, owner_slot_id=owner.id, routing_method="label",
                                                  base_ref="origin/master")
    await db.commit()
    labels = {904: [scope.dispatch_label, "area:backend", "priority:1"],
              905: [scope.dispatch_label, "area:backend", "priority:9"]}
    launched = []
    await _poll(db, scope, slots, labels, launched)  # 904 finds the slot held by 905's prepared attempt
    assert await _dispatched(db, scope) == [905]  # the holder is not locked out of its own reservation



@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pause_defers_ready_work_until_the_next_resumed_poll(db, monkeypatch):
    from app.services.agent_team_service import agent_team_service

    preset, slots, scope = await _team(db)
    pending = await _pending_item(db, scope, 9153)
    preset.autonomy_enabled = True
    preset.dispatch_paused = True
    await db.commit()
    launcher = AsyncMock(return_value=_Launched())
    monkeypatch.setattr(github_dispatch_service, "store_assignment", AsyncMock())

    for _ in range(3):
        await dispatch_ready(db, scope, slots, launcher=launcher,
            labels={9153: ["area:backend"]})
        await db.refresh(pending)
        assert (pending.dispatch_status, pending.pending_reason) == ("pending", "dispatch_paused")
    launcher.assert_not_awaited()
    assert pending.owner_slot_id is None
    assert await db.scalar(select(GithubWorkspace.id).where(GithubWorkspace.leased_item_id == pending.id)) is None

    await agent_team_service.set_dispatch_pause(db, preset.id, paused=False, reason="Drain complete")
    await db.refresh(pending)
    assert (pending.dispatch_status, pending.pending_reason) == ("pending", None)
    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels={9153: ["area:backend"]})
    assert (pending.dispatch_status, pending.pending_reason) == ("dispatched", None)
    launcher.assert_awaited_once()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pause_set_after_routing_fences_the_new_claim(db):
    preset, slots, scope = await _team(db)
    item = await _pending_item(db, scope, 9154)
    preset.autonomy_enabled = True
    await db.commit()
    owner, method = await github_dispatch_service.route_item(
        db, item, slots, ["area:backend"], leader_slot_id=preset.leader_slot_id)
    preset.dispatch_paused = True
    await db.commit()
    assert not await claim_start(
        db, scope, item, owner_slot_id=owner, routing_method=method, require_autonomy=True)
    assert (item.dispatch_status, item.pending_reason, item.owner_slot_id) == ("pending", "dispatch_paused", None)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_dispatch_pause_after_a_committed_claim_keeps_that_start_in_flight(db, monkeypatch):
    from app.services.agent_team_service import agent_team_service

    preset, slots, scope = await _team(db)
    preset.autonomy_enabled = True
    item = await _pending_item(db, scope, 9155)
    original = github_workspace_service.acquire

    async def acquire(session, claim_scope, claimed):
        assert claimed.dispatch_status == "dispatched"
        await agent_team_service.set_dispatch_pause(session, preset.id, paused=True, reason="Drain jobs")
        return await original(session, claim_scope, claimed)

    monkeypatch.setattr(github_workspace_service, "acquire", acquire)
    monkeypatch.setattr(github_dispatch_service, "store_assignment", AsyncMock())
    launcher = AsyncMock(return_value=_Launched())
    await dispatch_ready(db, scope, slots, launcher=launcher,
        labels={9155: ["area:backend"]}, require_autonomy=True)
    launcher.assert_awaited_once()
    assert item.dispatch_status == "dispatched" and preset.dispatch_paused


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("handoff_state", [None, "pending", "queued", "racing"])
async def test_review_round_stop_refuses_handoff(db, monkeypatch, handoff_state):
    _, (owner, target), scope = await _team(db)
    racing = handoff_state == "racing"
    if racing:
        handoff_state = "pending"
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=9022, issue_title="Stopped review", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched" if racing else "escalated",
        escalation_reason=None if racing else "review_rounds_exhausted",
        owner_slot_id=owner.id, handoff_state=handoff_state,
        handoff_target_slot_id=target.id if handoff_state else None,
        handoff_expires_at=datetime.utcnow() + timedelta(minutes=10) if handoff_state == "queued" else None,
    )
    db.add(item)
    await db.flush()
    workspace = await _lease_for(db, scope, item)
    notify = AsyncMock()
    monkeypatch.setattr(github_dispatch_service, "_notify_handoff", notify)
    if racing:
        async def stop_during_config(_workspace):
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id)
                .values(dispatch_status="escalated", escalation_reason="review_rounds_exhausted")
                .execution_options(synchronize_session=False))
            await db.commit()
            return None

        monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", stop_during_config)
        with pytest.raises(ValueError, match="handoff state changed"):
            await github_dispatch_service.accept_handoff(
                db, item, target.id, accepting_pane_pid=202, accepting_pane_proc_start="2002")
    else:
        with pytest.raises(ResumeAttemptError, match="review stop"):
            await github_dispatch_service.initiate_handoff(
                db, item, scope, initiating_slot_id=owner.id, target_slot_id=target.id)
    if not racing and handoff_state == "pending":
        with pytest.raises(ResumeAttemptError, match="review stop"):
            await github_dispatch_service.accept_handoff(
                db, item, target.id, accepting_pane_pid=202, accepting_pane_proc_start="2002")
    elif handoff_state == "queued":
        await github_dispatch_service._advance_queued_handoffs(db, scope, require_autonomy=False)
    await db.refresh(item)
    await db.refresh(workspace)
    await db.refresh(owner)
    assert item.escalation_reason == "review_rounds_exhausted"
    assert item.owner_slot_id == owner.id and item.handoff_state == handoff_state
    assert workspace.leased_item_id == item.id
    notify.assert_not_awaited()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_host_hold_queues_leader_reroute(db, monkeypatch, late):
    _, (owner, target), scope = await _team(db)
    item = GithubWorkItem(scope_id=scope.id, issue_number=9022, issue_title="Reroute", issue_url="u",
        github_updated_at=datetime.utcnow(), dispatch_status="dispatched", owner_slot_id=owner.id,
        approval_round_count=1)
    db.add(item)
    await db.flush()
    await _lease_for(db, scope, item)
    await db.commit()
    blocked = not late
    monkeypatch.setattr(github_dispatch_service, "_host_wait_reason", lambda **_: "queued_low_disk" if blocked else None)

    async def record(*_args, **_kwargs):
        nonlocal blocked
        blocked = True
        return None

    monkeypatch.setattr(github_dispatch_service, "_record_handoff_reassignment", record)
    notice = await github_dispatch_service.stage_plan_reroute(db, item, scope, target.id, actor={}, request_id=1)
    assert notice is None and item.handoff_state == "queued" and item.owner_slot_id == owner.id


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["disk", "memory"])
async def test_an_exception_for_one_of_two_host_problems_still_queues(db, monkeypatch, second):
    """#3705. Work waits for the other problem. With an exception for both it starts, and with an end it waits again."""
    from app.services import host_levels
    from app.services.instance_identity import install_factory_instance
    from tests.test_host_levels import CRITICAL, disk
    from tests.test_host_memory import MEMORY, reading

    levels = host_levels.HostLevels(None)
    levels.observe((disk(**CRITICAL), *([disk("8:2", "/tmp", **CRITICAL)] if second == "disk" else [])))
    if second == "memory":
        levels.observe_memory(reading(free=1))
    monkeypatch.setattr("app.services.github_dispatch_service.host_levels", levels)
    # The dispatcher also reads the memory itself: an exception for a disk does not cover that.
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: 1 if second == "memory" else 999_999)
    await install_factory_instance(await db.connection())
    _, slots, scope = await _team(db)
    launches = []

    async def launcher(db_, preset_id, request):
        launches.append(request)
        return SimpleNamespace(launch_id=106)

    item, later = (GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="work", issue_url="u",
                                  github_updated_at=datetime.utcnow(), dispatch_status="pending") for number in (51, 52))

    async def dispatched(item):
        db.add(item)
        await db.commit()
        await dispatch_ready(db, scope, slots, launcher=launcher, labels={item.issue_number: ["area:backend"]})
        await db.refresh(item)
        return item.dispatch_status, item.pending_reason

    async def allowed(_db):
        pass

    keys = [("8:1", "free_space"), MEMORY if second == "memory" else ("8:2", "free_space")]
    waits = "queued_low_memory" if second == "memory" else "queued_low_disk"
    actor = {"actor_kind": "operator", "actor_reference": "shared-operator-credential"}
    assert await dispatched(item) == ("pending", "queued_low_disk")
    first = await levels.start_exception(db, keys[0], actor, allowed)
    assert await dispatched(item) == ("pending", waits) and not launches
    assert "You can start anyway." in github_dispatch_service.host_warning()
    await levels.start_exception(db, keys[1], actor, allowed)
    assert github_dispatch_service.host_warning() is None
    assert await dispatched(item) == ("dispatched", None) and len(launches) == 1
    levels.end_exception(first.id, actor)
    assert await dispatched(later) == ("pending", "queued_low_disk") and len(launches) == 1
