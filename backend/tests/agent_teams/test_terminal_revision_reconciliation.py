"""Terminal revision maintenance preserves attempt authority and delivery evidence."""
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubAttemptScopeRevision,
    GithubWorkItem, GithubWorkspace, MailTeamMember, TeamGithubScope,
)
from app.services.github_watcher_service import github_watcher_service
from tests.auth_clients import EMERGENCY_KEY, admin, anonymous, gated_app, member
from tests.agent_teams.test_repository_identity import store as store  # SQLite, or the opt-in PostgreSQL database


@asynccontextmanager
async def _reconciliation_database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db():
    async with _reconciliation_database() as session:
        yield session


async def seed(db, *, item_status="merged", revision_status="active", current=True):
    preset = AgentTeamPreset(name="Test", created_by="test")
    db.add(preset)
    await db.flush()
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="test", repo_name="test", repo_path="/test")
    slot = AgentTeamSlot(preset_id=preset.id, position=0, display_name="Owner", provider="codex-cli",
                         repo_id="test", repo_path="/test", repo_name="test")
    db.add_all([scope, slot])
    await db.flush()
    member = MailTeamMember(identity_key=f"test:{slot.id}", display_name="Owner", repo_id="test",
                            repo_path="/test", repo_name="test", participant_kind="team_slot",
                            team_preset_id=preset.id, team_slot_id=slot.id)
    item = GithubWorkItem(scope_id=scope.id, issue_number=492, issue_title="Test", issue_url="test",
                          github_updated_at=datetime.utcnow(), dispatch_status=item_status,
                          dispatch_nonce="synthetic-current-attempt", active_scope_revision=1,
                          owner_slot_id=slot.id, attempt_phase="implementation", retry_count=2)
    db.add_all([member, item])
    await db.flush()
    workspace = GithubWorkspace(scope_id=scope.id, path=f"/test/{item.id}", leased_item_id=item.id,
                                 lease_token="synthetic-lease")
    db.add(workspace)
    await db.flush()
    revision = GithubAttemptScopeRevision(
        work_item_id=item.id, dispatch_nonce=item.dispatch_nonce if current else "synthetic-old-attempt",
        revision=1, owner_slot_id=slot.id, owner_member_id=member.id, phase="implementation",
        execution_target="workspace", summary="Test", allowed_paths=["test.py"], allowed_actions=[],
        allowed_commands=[], prohibited_actions=[], tool_fallbacks={}, baseline_head_sha="baseline",
        baseline_tree_sha="tree", originating_escalation_reason="test", expected_workspace_id=workspace.id,
        expected_lease_token_hash="synthetic-hash", max_failed_heads=3, failed_head_count=2,
        status=revision_status,
    )
    db.add(revision)
    await db.commit()
    return scope, item, revision, workspace


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_issue_closure_completes_current_revision_without_proving_delivery(db):
    scope, item, revision, workspace = await seed(db, item_status="dispatched")
    await github_watcher_service._complete_and_notify(
        db, scope, item, issue={"state": "closed", "closed_at": "2026-10-13T01:00:00Z"})
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "completed"
    assert revision.status == "completed"
    assert revision.completed_at is not None
    assert revision.failed_head_count == 2
    assert item.retry_count == 2
    assert workspace.leased_item_id == item.id
    facts = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "delivery_evidence"))).all()
    assert len(facts) == 1
    assert facts[0].delivery_outcome == "unknown"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_terminal_report_is_read_only_and_excludes_private_authority(db):
    from app.services.github_terminal_revision_service import terminal_revision_report
    scope, item, revision, _workspace = await seed(db)
    before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    report = await terminal_revision_report(db, scope.preset_id)
    assert report["truncated"] is False
    row = report["revisions"][0]
    assert row["work_item_id"] == item.id
    assert row["revision_id"] == revision.id
    assert row["current_attempt"] is True
    assert row["proposed_status"] == "completed"
    assert len(row["context_sha256"]) == 64
    assert "synthetic-current-attempt" not in str(report)
    assert "synthetic-lease" not in str(report)
    assert revision.status == "active"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == before


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("current,status,outcome", [(True,"active","completed"),
    (True,"submitted","completed"), (True,"approved","superseded"), (False,"active","superseded")])
async def test_operator_reconciles_only_selected_revision_and_records_actor(db, current, status, outcome):
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    scope, item, revision, workspace = await seed(db, current=current, revision_status=status)
    row = (await terminal_revision_report(db, scope.preset_id))["revisions"][0]
    result = await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"],
                                              "test-reconcile", "Inspect the terminal item.")
    assert result["status"] == "reconciled"
    await db.refresh(revision)
    await db.refresh(item)
    assert revision.status == outcome
    assert revision.failed_head_count == 2
    assert item.retry_count == 2
    assert item.dispatch_status == "merged"
    assert workspace.leased_item_id == item.id
    events = (await db.scalars(select(FactoryAuditEvent))).all()
    assert len(events) == 1
    assert events[0].event_kind == "revision_outcome"
    assert events[0].actor_kind == "operator"
    assert events[0].delivery_outcome is None
    repeated = await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"],
                                                "test-reconcile", "Inspect the terminal item.")
    assert repeated["status"] == "already_reconciled"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["retry", "nonce", "status", "revision"])
async def test_reconcile_refuses_changed_context(db, change):
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    scope, item, revision, _workspace = await seed(db)
    row = (await terminal_revision_report(db, scope.preset_id))["revisions"][0]
    if change == "revision":
        await db.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id)
                         .values(failed_head_count=3).execution_options(synchronize_session=False))
    else:
        values = {"retry": {"retry_count": 3}, "nonce": {"dispatch_nonce": "synthetic-new-attempt"},
                  "status": {"dispatch_status": "dispatched"}}[change]
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(**values)
                         .execution_options(synchronize_session=False))
    await db.commit()
    with pytest.raises(ValueError, match="terminal_revision_context_changed"):
        await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"], "test-stale", "Inspect.")
    await db.rollback()
    await db.refresh(revision)
    assert revision.status == "active"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 0


async def store_creation_time(db, item, value):
    """Write the time as text. A bound time always has six digits on SQLite."""
    await db.execute(text(f"UPDATE github_work_items SET created_at = '{value}' WHERE id = {item.id}"))
    await db.commit()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("fraction", [".123456", ".000000", ".123450", ".100000", ""])
async def test_item_settles_whatever_its_creation_time(store, fraction):
    """#2931: PostgreSQL drops zeros at the end. An old SQLite row can have no fraction."""
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    async with store() as db:
        scope, item, revision, _workspace = await seed(db)
        await store_creation_time(db, item, f"2026-12-24 01:02:03{fraction}")
        await db.refresh(item)
        row = (await terminal_revision_report(db, scope.preset_id))["revisions"][0]
        await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"], "test-time", "Inspect.")
        await db.commit()
        await db.refresh(revision)
        assert revision.status == "completed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("read, now", [(".123450", ".123451"), (".000000", ".000001")])
async def test_changed_creation_time_is_refused(store, read, now):
    from app.services.github_terminal_revision_service import TerminalRevisionContextChanged, lock_terminal_transition
    async with store() as db:
        _scope, item, _revision, _workspace = await seed(db)
        await store_creation_time(db, item, f"2026-12-24 01:02:03{read}")
        await db.refresh(item)
        await store_creation_time(db, item, f"2026-12-24 01:02:03{now}")
        with pytest.raises(TerminalRevisionContextChanged):
            await lock_terminal_transition(db, item)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reconcile_audit_failure_rolls_back_revision(db, monkeypatch):
    from app.services import factory_audit_service as audit
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    scope, item, revision, _workspace = await seed(db)
    row = (await terminal_revision_report(db, scope.preset_id))["revisions"][0]
    async def failed(*_args, **_kwargs):
        raise RuntimeError("synthetic audit failure")
    monkeypatch.setattr(audit, "record_revision_outcome", failed)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"], "test-fail", "Inspect.")
    await db.rollback()
    await db.refresh(revision)
    assert revision.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_reconcile_replay_refuses_a_different_request(db):
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    scope, item, revision, _workspace = await seed(db)
    row = (await terminal_revision_report(db, scope.preset_id))["revisions"][0]
    await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"], "test-repeat", "Inspect.")
    with pytest.raises(ValueError, match="terminal_revision_replay_conflict"):
        await reconcile_terminal_revision(db, item, revision.id, row["context_sha256"], "test-repeat", "Different.")
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 1


@pytest.mark.asyncio
async def test_report_is_bounded_and_does_not_modify_old_attempts(db):
    from app.services.github_terminal_revision_service import terminal_revision_report
    scope, item, revision, _workspace = await seed(db)
    columns = [c.name for c in GithubAttemptScopeRevision.__table__.columns if c.name not in {"id", "created_at"}]
    values = {name:getattr(revision,name) for name in columns}
    for number in range(2, 103):
        db.add(GithubAttemptScopeRevision(**{**values, "revision":number}))
    await db.commit()
    report = await terminal_revision_report(db, scope.preset_id)
    assert len(report["revisions"]) == 100
    assert report["truncated"] is True
    assert await db.scalar(select(func.count()).select_from(GithubAttemptScopeRevision)
                           .where(GithubAttemptScopeRevision.status == "active")) == 102


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_foreign_revision_cannot_be_reconciled(db):
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    scope, item, _revision, _workspace = await seed(db)
    other_scope, _other_item, foreign, _other_workspace = await seed(db)
    row = (await terminal_revision_report(db, other_scope.preset_id))["revisions"][0]
    with pytest.raises(ValueError, match="terminal_revision_context_changed"):
        await reconcile_terminal_revision(db, item, foreign.id, row["context_sha256"], "test-foreign", "Inspect.")
    await db.rollback()
    await db.refresh(foreign)
    assert foreign.status == "active"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_changed_attempt_cannot_complete_from_a_stale_merge_object(db):
    from app.services.github_terminal_revision_service import TerminalRevisionContextChanged
    from app.services.github_verification_service import github_verification_service
    _scope, item, revision, _workspace = await seed(db, item_status="ready_for_review")
    await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id)
                     .values(dispatch_nonce="synthetic-new-attempt").execution_options(synchronize_session=False))
    await db.commit()
    with pytest.raises(TerminalRevisionContextChanged):
        await github_verification_service._mark_merged_with_fact(db, item, {"number":5}, source="test-stale")
    await db.rollback()
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "ready_for_review"
    assert revision.status == "active"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["item", "revision"])
async def test_reconciliation_refuses_a_concurrent_committed_change(tmp_path, monkeypatch, change):
    from app.services.github_terminal_revision_service import terminal_revision_report, reconcile_terminal_revision
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'terminal.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine,expire_on_commit=False)
    async with maker() as db:
        scope, item, revision, _workspace = await seed(db)
        row = (await terminal_revision_report(db,scope.preset_id))["revisions"][0]
        item_id, revision_id = item.id, revision.id
        await db.commit()
        original_execute = db.execute
        changed = False
        async def execute(statement,*args,**kwargs):
            nonlocal changed
            if not changed and str(statement).startswith("UPDATE github_work_items"):
                changed = True
                async with maker() as other:
                    if change == "item":
                        await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                                             .values(pr_number=7))
                    else:
                        await other.execute(update(GithubAttemptScopeRevision)
                            .where(GithubAttemptScopeRevision.id == revision_id).values(failed_head_count=3))
                    await other.commit()
            return await original_execute(statement,*args,**kwargs)
        monkeypatch.setattr(db,"execute",execute)
        with pytest.raises(ValueError,match="terminal_revision_context_changed"):
            await reconcile_terminal_revision(db,item,revision_id,row["context_sha256"],"test-race","Inspect.")
        await db.rollback()
        await db.refresh(revision)
        assert changed
        assert revision.status == "active"
        assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 0
    await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_merge_revision_audit_failure_rolls_back_delivery_and_terminal_state(db, monkeypatch):
    from app.services import factory_audit_service as audit
    from app.services.github_verification_service import github_verification_service
    _scope, item, revision, _workspace = await seed(db, item_status="ready_for_review")
    async def failed(*_args, **_kwargs):
        raise RuntimeError("synthetic audit failure")
    monkeypatch.setattr(audit,"record_revision_outcome",failed)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        await github_verification_service._mark_merged_with_fact(db,item,{"number":5},source="test-rollback")
    await db.rollback()
    await db.refresh(item)
    await db.refresh(revision)
    assert item.dispatch_status == "ready_for_review"
    assert revision.status == "active"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_maintenance_conflict_records_a_fresh_recovery_escalation(db):
    from fastapi import Response
    from app.api.v1.factory_maintenance import IntegrationOutcome, integration_outcome

    scope, item, revision, _workspace = await seed(db, item_status="dispatched")
    request = IntegrationOutcome(
        operation_id="first-conflict",
        expected_dispatch_nonce=item.dispatch_nonce,
        expected_scope_revision=revision.revision,
        expected_owner_slot=item.owner_slot_id,
        outcome="needs_coordination",
    )
    args = (scope.preset_id, item.id)
    result = await integration_outcome(*args, request, Response(), db=db)
    assert result["status"] == "recorded"
    await db.refresh(item)
    first_escalation = item.recovery_escalated_at
    assert first_escalation is not None
    assert item.escalation_reason == "integration_update_conflict"

    replay = await integration_outcome(*args, request, Response(), db=db)
    assert replay["status"] == "already_recorded"
    assert item.recovery_escalated_at == first_escalation
    item.dispatch_status = "dispatched"
    item.escalation_reason = None
    await db.commit()
    result = await integration_outcome(
        *args, request.model_copy(update={"operation_id": "second-conflict"}), Response(), db=db
    )
    assert result["status"] == "recorded"
    await db.refresh(item)
    assert item.recovery_escalated_at > first_escalation
    assert item.retry_count == 2
    assert item.active_scope_revision == revision.revision


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_member_reads_the_terminal_revisions_and_only_an_admin_reconciles_one(monkeypatch):
    monkeypatch.setattr(settings, "operator_token", EMERGENCY_KEY)
    async with _reconciliation_database() as db:
        scope, item, revision, _workspace = await seed(db)
        root = f"/api/v1/agent-teams/presets/{scope.preset_id}"
        url = f"{root}/work-items/{item.id}/terminal-revisions/{revision.id}/reconcile"
        body = {"operation_id": "test-api", "expected_context_sha256": "a" * 64, "reason": "Inspect the terminal item."}
        with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
            async with anonymous(app) as nobody, member(app, db) as reader, admin(app, db) as caller:
                for header in (None, "wrong"):
                    headers = {"Origin": "http://localhost:5173"} | ({"X-Synth-City-Operator-Token": header} if header else {})
                    assert (await nobody.get(root + "/terminal-revisions", headers=headers)).status_code == 401
                    assert (await nobody.post(url, headers=headers, json=body)).status_code == 401
                report = await reader.get(root + "/terminal-revisions", headers={"Origin": "http://localhost:5173"})
                assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
                (row,) = report.json()["revisions"]
                assert row["details_redacted"] is True and "context_sha256" not in row  # the digest is for who may act
                refused = await reader.post(url, json=body)
                assert (refused.status_code, refused.json()["detail"]) == (403, {"code": "admin_required"})
                await db.refresh(revision)
                assert revision.status == "active"  # neither nobody nor a member changed it
                report = await caller.get(root + "/terminal-revisions")
                assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
                body["expected_context_sha256"] = report.json()["revisions"][0]["context_sha256"]
                response = await caller.post(url, headers={"Origin": "http://localhost:5173"}, json=body)
                assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        audit = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.operation_id == "terminal_revision_reconcile:test-api",
        ))).one()
        assert (audit.actor_kind, audit.via) == ("operator", "ui")
        await db.refresh(revision)
        assert revision.status == "completed"
