"""Silent Supervisor notice gaps appear in Operations Health."""
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.database import _repair_open_findings_index
from app.models.database import (
    AgentTeamPreset, Campaign, CampaignSnapshot, MailExternalActor, MailMessage, OperationsFinding,
)
from app.services import campaign_ask_service as asks
from app.services import campaign_pace_service as pace
from app.services import github_leader_recovery_service as recovery
from app.services.agent_team_service import agent_team_service
from app.services.agent_team_supervisor_service import bind_supervisor, supervisor_checkin
from app.services.factory_audit_service import context_key_for
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_effort_limit_service import EffortLimitError, effort_limit_service
from app.services.github_verification_service import github_verification_service
from app.services.github_watcher_service import _notify_milestone_exit
from app.services.operations_health_service import (
    operations_health_service, record_uncovered_notice, resolve_uncovered_notices,
)
from app.services.provider_refusal_notice_service import send_provider_refusal_notices
from app.services.user_sessions import signin_enabled
from app.services.wake_followup_service import wake_followup_service
from tests.agent_teams.test_github_approval_service import _make_timed_attempt, monitor, request_plan
from tests.agent_teams.test_leader_recovery import _cancel, _ready_attempt
from tests.agent_teams.test_scope_amendments import _make_healthy_attempt

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
REASON = "supervisor_notice_uncovered"
NOW = datetime(2026, 12, 14)


async def _verification(db, team, _patch):
    team.item.pr_number = 52
    await github_verification_service._add_operator_not_fired(db, team.scope, team.item, {
        "head_sha": "a" * 40, "code": "manual_policy", "detail": "Manual merge required.",
    })


async def _operations_health(db, team, _patch):
    await operations_health_service._open(db, kind="item_skipped", subject=f"item:{team.item.id}",
                                          detail="Verification skipped this work item.", scope_id=team.scope.id)


async def _milestone(db, team, _patch):
    await _notify_milestone_exit(db, team.scope, team.item, "vNext")
    assert await db.scalar(select(MailMessage.id).where(MailMessage.recipient_member_id == team.owner.id))


async def _final_snapshot(db, team):
    key = await context_key_for(db, "team", team.preset.id)
    campaign = Campaign(team_context_key=key, preset_id=team.preset.id,
                        selector="label:all", status="finished", started_at=NOW, finished_at=NOW)
    db.add(campaign)
    await db.flush()
    snapshot = CampaignSnapshot(campaign_id=campaign.id, version=1, purpose="final",
                                calculation_version="test", created_by="operator", payload={})
    db.add(snapshot)
    await db.flush()
    return snapshot


async def _finish_ask(db, team, _patch):
    await asks.send_finish_batch(db, team.preset.id, await _final_snapshot(db, team))
    assert await db.scalar(select(MailMessage.id).where(MailMessage.recipient_member_id == team.leader.id))


async def _pace(db, team, _patch):
    team.preset.leader_slot_id = None
    pace.enqueue(db, await _final_snapshot(db, team))
    await db.commit()
    assert await pace.poll_once(async_sessionmaker(db.bind, expire_on_commit=False), now=NOW) == 0


async def _wake(db, team, _patch):
    await wake_followup_service._send_notices(db, team.owner, SimpleNamespace(created_at=NOW), 7, set())
    assert await db.scalar(select(MailMessage.id).where(MailMessage.recipient_member_id == team.leader.id))


async def _effort(db, team, _patch):
    team.item.effort_limit_minutes = 60
    team.scope.max_item_effort_minutes = 60
    await db.commit()
    with pytest.raises(EffortLimitError) as refused:
        await effort_limit_service.extend(
            db, work_item_id=team.item.id, dispatch_nonce=team.item.dispatch_nonce, leader_member_id=team.leader.id,
            minutes=1, reason="More work remains.", evidence="Focused check remains.", expected_extension_minutes=0,
        )
    assert refused.value.code == "extension_exceeds_ceiling"


async def _dispatch(db, team, patch):
    await request_plan(db, team, minutes=0)
    patch.setattr(github_dispatch_service, "_leader_is_active", AsyncMock(return_value=False))
    await monitor(db, team, minutes=5)
    reminder = await db.scalar(select(MailMessage).where(
        MailMessage.delivery_key.like("leader-ack-reminder:%")))
    assert reminder.recipient_member_id == team.leader.id


async def _provider_refusal(db, team, _patch):
    await send_provider_refusal_notices(
        db, preset_id=team.preset.id, slot_id=team.owner.team_slot_id, binding_id=1,
        started_at=NOW, supervisor_actor_id=team.preset.supervisor_actor_id, leader_slot_id=team.preset.leader_slot_id,
    )
    assert await db.scalar(select(MailMessage.id).where(MailMessage.recipient_member_id == team.leader.id))


async def _assert_notice_outcome(db, preset_id, notice, actor_id):
    rows = (await db.scalars(select(OperationsFinding).where(OperationsFinding.kind == REASON))).all()
    supervisor_mail = (await db.scalars(select(MailMessage).where(
        MailMessage.audience_type == "team_preset", MailMessage.audience_id == str(preset_id)))).all()
    if actor_id is None:
        (finding,) = rows
        assert finding.status == "open"
        assert f"Team {preset_id} " in finding.detail and notice in finding.detail
        assert not supervisor_mail
    else:
        assert not rows
        (message,) = supervisor_mail
        assert message.payload["supervisor_actor_id"] == actor_id


@pytest.mark.parametrize(("notice", "trigger"), [
    ("auto_merge_not_fired", _verification),
    ("operations_finding", _operations_health),
    ("issue_milestone_changed", _milestone),
    ("campaign_finish_ask", _finish_ask),
    ("campaign_pace_request", _pace),
    ("wake_followup_silent", _wake),
    ("effort_ceiling_reached", _effort),
    ("leader_ack_wait", _dispatch),
    ("provider_refusal", _provider_refusal),
])
@pytest.mark.parametrize("bound", [False, True])
async def test_notice_site_reports_only_the_missing_supervisor_delivery(db, tmp_path, monkeypatch, notice, trigger, bound):
    team = await _make_timed_attempt(db, monkeypatch, tmp_path)
    team.preset = await db.get(AgentTeamPreset, team.scope.preset_id)
    actor_id = None
    if bound:
        actor = MailExternalActor(actor_key="s2b-supervisor", display_name="Supervisor",
                                  kind="supervisor", token_hash="fixture")
        db.add(actor)
        await db.flush()
        actor_id = actor.id
        team.preset.supervisor_actor_id = actor_id
        team.preset.supervisor_binding_source = "factory"
    await db.commit()
    preset_id = team.preset.id
    await trigger(db, team, monkeypatch)
    await db.commit()
    await _assert_notice_outcome(db, preset_id, notice, actor_id)


@pytest.mark.parametrize("binding_disappears", [False, True])
async def test_recovery_notice_observes_binding_after_action_commit(db, tmp_path, monkeypatch, binding_disappears):
    healthy = await _make_healthy_attempt(db, monkeypatch, tmp_path)
    team = await _ready_attempt(db, healthy)
    preset_id = team.preset.id
    actor_id = team.supervisor.id
    notify = recovery._notify

    async def deliver(db, ctx, **kwargs):
        if binding_disappears:
            await db.refresh(team.revision)
            assert team.revision.status == "superseded"
            team.preset.supervisor_actor_id = None
            await db.commit()
        return await notify(db, ctx, **kwargs)

    monkeypatch.setattr(recovery, "_notify", deliver)
    result = await _cancel(db, team, team.leader_session)
    assert result["status"] == "cancelled"
    assert result["notice"] == ("operations_finding" if binding_disappears else "sent")
    await _assert_notice_outcome(db, preset_id, "leader_recovery", None if binding_disappears else actor_id)


async def test_uncovered_finding_is_deduplicated_with_signin_off(db, tmp_path, monkeypatch):
    team = await _make_timed_attempt(db, monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    assert not signin_enabled()

    await _verification(db, team, monkeypatch)
    await _verification(db, team, monkeypatch)
    await db.commit()

    await _assert_notice_outcome(db, team.scope.preset_id, "auto_merge_not_fired", None)
    monkeypatch.setattr(operations_health_service, "_session", async_sessionmaker(db.bind, expire_on_commit=False))
    assert REASON in (await operations_health_service.health())["reasons"]


async def test_missed_notice_resolves_on_current_checkin_and_recurs_on_a_later_gap(db, tmp_path, monkeypatch):
    team = await _make_timed_attempt(db, monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "github_oauth_client_id", "")
    assert not signin_enabled()
    monkeypatch.setattr(operations_health_service, "_session", async_sessionmaker(db.bind, expire_on_commit=False))
    preset_id = team.scope.preset_id
    actor = MailExternalActor(actor_key="s2b-restored", display_name="Supervisor", kind="supervisor", token_hash="fixture")
    db.add(actor)
    await db.commit()
    assert (await operations_health_service.health())["health"] == "ok"

    await _verification(db, team, monkeypatch)
    await db.commit()
    assert (await operations_health_service.health())["reasons"] == [REASON]
    original_id = await db.scalar(select(OperationsFinding.id))

    await bind_supervisor(db, preset_id, actor_id=actor.id, grace_seconds=None, set_grace=False, now=NOW)
    assert (await operations_health_service.health())["reasons"] == [REASON]
    with pytest.raises(PermissionError, match="supervisor_actor_not_bound"):
        await supervisor_checkin(db, SimpleNamespace(id=actor.id + 1), preset_id,
                                 NOW + timedelta(minutes=10), now=NOW)
    assert (await operations_health_service.health())["reasons"] == [REASON]

    async def check_in(now):
        await supervisor_checkin(db, actor, preset_id, now + timedelta(minutes=10), now=now)

    await check_in(NOW)
    assert (await operations_health_service.health())["health"] == "ok"
    await check_in(NOW + timedelta(minutes=1))
    original = await db.get(OperationsFinding, original_id, populate_existing=True)
    assert (original.status, original.resolved_at) == ("resolved", NOW)

    await bind_supervisor(db, preset_id, actor_id=None, grace_seconds=None, set_grace=False,
                          now=NOW + timedelta(minutes=2))
    assert (await operations_health_service.health())["health"] == "ok"
    await _verification(db, team, monkeypatch)
    await db.commit()
    assert (await operations_health_service.health())["reasons"] == [REASON]
    episodes = (await db.scalars(select(OperationsFinding).order_by(OperationsFinding.id))).all()
    assert [(row.subject, row.status) for row in episodes] == [(original.subject, "resolved"), (original.subject, "open")]

    restored_at = NOW + timedelta(minutes=3)
    await bind_supervisor(db, preset_id, actor_id=actor.id, grace_seconds=None, set_grace=False, now=restored_at)
    await check_in(restored_at)
    assert (await operations_health_service.health())["health"] == "ok"


async def test_deleted_team_resolves_only_its_uncovered_notices(db, monkeypatch):
    monkeypatch.setattr(operations_health_service, "_session", async_sessionmaker(db.bind, expire_on_commit=False))
    db.add_all([AgentTeamPreset(id=7, name="Leaving"), AgentTeamPreset(id=70, name="Uncovered")])
    await db.flush()
    await record_uncovered_notice(db, 7, "auto_merge_not_fired")
    await record_uncovered_notice(db, 7, "leader_recovery")
    await record_uncovered_notice(db, 70, "leader_recovery")
    db.add(OperationsFinding(kind="item_skipped", subject="team:7:unrelated", detail="Verification skipped."))
    await db.commit()

    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("Synthetic deletion commit failure")))
        with pytest.raises(RuntimeError, match="Synthetic deletion commit failure"):
            await agent_team_service.delete_preset(db, 7)
    assert await db.get(AgentTeamPreset, 7) is not None
    assert (await operations_health_service.health())["open_findings"] == 4

    await agent_team_service.delete_preset(db, 7)
    assert await db.get(AgentTeamPreset, 7) is None
    rows = (await db.scalars(select(OperationsFinding).order_by(OperationsFinding.subject))).all()
    assert [(row.subject, row.status) for row in rows] == [
        ("team:70:leader_recovery", "open"),
        ("team:7:auto_merge_not_fired", "resolved"),
        ("team:7:leader_recovery", "resolved"),
        ("team:7:unrelated", "open"),
    ]
    assert (await operations_health_service.health())["open_findings"] == 2
    await agent_team_service.delete_preset(db, 70)
    assert (await operations_health_service.health())["reasons"] == ["item_skipped"]


async def test_recovery_notice_insert_locks_the_authorized_team_on_postgresql(db, tmp_path, monkeypatch):
    team = await _make_timed_attempt(db, monkeypatch, tmp_path)
    actor = MailExternalActor(actor_key="s2b-lock", display_name="Supervisor", kind="supervisor", token_hash="fixture")
    db.add(actor)
    await db.flush()
    preset = await db.get(AgentTeamPreset, team.scope.preset_id)
    preset.supervisor_actor_id = actor.id
    await db.commit()

    execute = db.execute
    statements = []

    async def trace(statement, *args, **kwargs):
        statements.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", trace)
    assert await recovery._insert_notice(
        db, preset_id=preset.id, leader_member_id=team.leader.id, supervisor_actor_id=actor.id,
        key="leader-recovery:lock-fixture", subject="Leader recovery", body="Synthetic notice.", payload={},
    )
    (insert,) = statements
    assert insert.startswith("INSERT INTO mail_messages ")
    assert re.search(r"EXISTS \(SELECT agent_team_presets\.id FROM agent_team_presets WHERE .*?"
                     r"agent_team_presets\.supervisor_actor_id .*? FOR UPDATE\)", insert)


@pytest.mark.parametrize("stale_target", ["bound", "deleted"])
async def test_finding_requires_the_same_team_to_still_be_uncovered(db, stale_target):
    actor = MailExternalActor(actor_key="s2b-bound", display_name="Supervisor", token_hash="fixture")
    db.add(actor)
    await db.flush()
    bound = AgentTeamPreset(name="Bound", supervisor_actor_id=actor.id)
    uncovered = AgentTeamPreset(name="Uncovered")
    db.add_all([bound, uncovered])
    await db.flush()
    preset_id = bound.id if stale_target == "bound" else max(bound.id, uncovered.id) + 1

    assert not await record_uncovered_notice(db, preset_id, "leader_recovery")
    assert await db.scalar(select(OperationsFinding.id)) is None


async def test_uncovered_notice_recurs_with_one_statement_on_every_dialect(db, monkeypatch):
    """#2408: SQLite and PostgreSQL run the same statement, so both keep resolved episodes as history."""
    team = AgentTeamPreset(name="Uncovered")
    db.add(team)
    await db.flush()

    def no_dialect_branch(*args, **kwargs):
        pytest.fail("the notice path read the database dialect")

    monkeypatch.setattr(db, "get_bind", no_dialect_branch)
    scalar, statements = db.scalar, []

    async def trace(statement, *args, **kwargs):
        statements.append(statement)
        return await scalar(statement, *args, **kwargs)

    monkeypatch.setattr(db, "scalar", trace)
    assert await record_uncovered_notice(db, team.id, "auto_merge")
    assert await record_uncovered_notice(db, team.id, "auto_merge")
    await resolve_uncovered_notices(db, team.id, now=NOW)
    assert await record_uncovered_notice(db, team.id, "auto_merge")
    monkeypatch.undo()

    episodes = (await db.scalars(select(OperationsFinding).order_by(OperationsFinding.id))).all()
    assert [(row.status, row.occurrences) for row in episodes] == [("resolved", 2), ("open", 1)]
    assert len({id(statement) for statement in statements}) == 1
    postgres_sql = " ".join(str(statements[0].compile(dialect=postgresql.dialect())).split())
    assert "ON CONFLICT (kind, subject) WHERE status = 'open' DO UPDATE" in postgres_sql
    (index,) = [index for index in OperationsFinding.__table__.indexes if index.name == "uix_operations_findings_open"]
    assert str(CreateIndex(index).compile(dialect=postgresql.dialect())).endswith("WHERE status = 'open'")

    # The startup repair is for older PostgreSQL databases only: it never touches SQLite.
    executed = []
    listener = lambda *args: executed.append(args[2])  # noqa: E731
    index_sql = text("SELECT sql FROM sqlite_master WHERE name = 'uix_operations_findings_open'")
    async with db.bind.begin() as conn:
        before = await conn.scalar(index_sql)
        event.listen(conn.sync_connection, "before_cursor_execute", listener)
        await _repair_open_findings_index(conn)
        event.remove(conn.sync_connection, "before_cursor_execute", listener)
        assert (executed, await conn.scalar(index_sql)) == ([], before)
