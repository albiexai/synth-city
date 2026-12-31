"""SQLite compatibility migration regressions."""

import hashlib
import json
import os
import re
from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.models.database  # noqa: F401
from app.database import (
    Base,
    _run_sqlite_compat_migrations,
    _sqlite_agent_team_slots_has_unique_preset_repo_index,
    _sqlite_columns,
    _sqlite_migrate_wait_repositories,
    _sqlite_rebuild_agent_team_slots,
)
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, FactoryContextKey, FactoryUser, GithubCheckRunHistory, GithubMilestoneWait, GithubWorkItem,
    MailAgentSession, MailExternalActor, MailMessage, MailTeamMember, TeamGithubScope,
)
from app.services.campaign_ask_service import _requests

pytestmark = pytest.mark.invariant


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
@pytest.mark.parametrize(("table", "fields"), [
    ("github_attempt_scope_revisions", {"previous_initial_ack_at": True, "initial_ack_restored": True}),
    ("maintainer_messages", {"urgent": False, "rate_limited_until": True}),
    ("team_github_scopes", {"max_review_rounds": True}),
    ("github_work_items", {"review_round_state": True}),
    ("host_monitoring_gaps", {"start_proven": True}),
])
async def test_additive_metadata_is_added_on_startup(tmp_path, monkeypatch, dialect, table, fields):
    from app import database
    from app.config import settings

    url = f"sqlite+aiosqlite:///{tmp_path / 'old-approval.db'}"
    schema = None
    if dialect == "postgresql":
        url = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("Set SYNTH_CITY_TEST_POSTGRES_URL to a disposable database")
        pytest.importorskip("asyncpg")
        schema = f"amendment_ack_{uuid4().hex}"
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}} if schema else {})
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "test_instance", True)

    def columns(conn):
        return {column["name"]: column["nullable"] for column in inspect(conn).get_columns(table)}

    try:
        async with engine.begin() as conn:
            if schema:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(Base.metadata.create_all)
            for name in sorted(fields.keys() & (await conn.run_sync(columns)).keys()):
                await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {name}"))
        for _startup in range(2):
            await database.init_db()
            async with engine.connect() as conn:
                columns_after_start = await conn.run_sync(columns)
                assert {name: columns_after_start.get(name) for name in fields} == fields
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


@pytest.mark.asyncio
async def test_design_followup_destination_upgrade_preserves_existing_uncertain_rows():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.exec_driver_sql(
                "CREATE TABLE campaign_design_findings (id INTEGER PRIMARY KEY, publication VARCHAR NOT NULL)"
            )
            await conn.exec_driver_sql("INSERT INTO campaign_design_findings VALUES (1, 'uncertain')")
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                result = await conn.exec_driver_sql(
                    "SELECT publication, publication_destination FROM campaign_design_findings WHERE id = 1"
                )
                assert result.one() == ("uncertain", None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_hot_lookup_indexes_upgrade_and_are_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    observed = datetime(2026, 11, 30, 12)
    lookup_id = 17

    def digest(number):
        return hashlib.sha256(f"lookup-fixture-{number}".encode()).hexdigest()

    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            async with AsyncSession(bind=conn) as session:
                member = MailTeamMember(identity_key="fixture-member", repo_id="fixture", repo_path="/fixture",
                                        repo_name="fixture", display_name="Fixture")
                session.add(member)
                await session.flush()
                for number in range(1, 33):
                    session.add_all((
                        MailAgentSession(member_id=member.id, source="mcp", session_key=f"fixture-{number}",
                                         capability_token_hash=digest(number)),
                        MailMessage(kind="context_request", body_markdown="Fixture", audience_type="work_item",
                                    audience_id=str(number), delivery_key=f"campaign-ask:fixture:{number}",
                                    payload={"kind": "campaign_ask", "campaign_id": number, "work_item_id": number}),
                        GithubCheckRunHistory(repository="fixture/repo", check_run_id=number, head_sha=f"head-{number}",
                                              scope_id=number, required=True, observed_at=observed),
                        FactoryContextKey(key_kind="item", numeric_id=number, context_key=f"fixture-{number}",
                                          retired_at=observed),
                    ))
                await session.commit()
            await conn.commit()

            lookups = {
                "ix_mail_agent_sessions_capability_token_hash": select(MailAgentSession).where(
                    MailAgentSession.capability_token_hash == digest(lookup_id)).order_by(MailAgentSession.id),
                "ix_mail_messages_work_item_payload": select(MailMessage.id).where(
                    MailMessage.indexed_payload_key("work_item_id").as_integer() == lookup_id),
                "ix_mail_messages_audience": select(MailMessage.id).where(
                    MailMessage.audience_type == "work_item", MailMessage.audience_id == str(lookup_id)),
                "ix_mail_messages_campaign_payload": _requests(lookup_id),
                "ix_github_check_run_history_scope_head": select(GithubCheckRunHistory.check_run_id).where(
                    GithubCheckRunHistory.scope_id == lookup_id, GithubCheckRunHistory.repository == "fixture/repo",
                    GithubCheckRunHistory.head_sha.in_([f"head-{lookup_id}"])),
                "ix_factory_context_keys_kind_numeric": select(FactoryContextKey.context_key).where(
                    FactoryContextKey.key_kind == "item", FactoryContextKey.numeric_id == lookup_id),
            }
            catalog = text("SELECT name FROM sqlite_master WHERE type = 'index'")
            existing = set((await conn.scalars(catalog)).all())
            assert existing.isdisjoint(lookups)
            before = {name: (await conn.execute(query)).all() for name, query in lookups.items()}
            assert all(len(rows) == 1 for rows in before.values())
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                assert set((await conn.scalars(catalog)).all()) >= existing | lookups.keys()
                for name, query in lookups.items():
                    compiled = query.compile(dialect=conn.dialect, compile_kwargs={"render_postcompile": True})
                    parameters = tuple(compiled.params[key] for key in compiled.positiontup)
                    plan = (await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(compiled), parameters)).all()
                    assert any("SEARCH " in row.detail and name in row.detail for row in plan), (name, plan)
                    assert (await conn.execute(query)).all() == before[name]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_milestone_wait_upgrade_stamps_only_provable_repositories():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    observed = datetime(2026, 11, 26, 9)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                team = AgentTeamPreset(name="Existing waits")
                session.add(team)
                await session.flush()
                scopes = [
                    TeamGithubScope(preset_id=team.id, repo_owner=owner, repo_name=name, repo_path=f"/tmp/{index}")
                    for index, (owner, name) in enumerate([
                        ("first", "Repo"), ("second", "repo"), ("first", "moved"),
                        ("first", "secure"), ("first", "Secure-Other"), ("first", "bad name"),
                    ])
                ]
                session.add_all(scopes)
                await session.flush()
                for scope, before, after in [
                    (scopes[0], "repo", "Repo"),
                    (scopes[2], "original", "moved"),
                    (scopes[3], "[redacted]", "[redacted]"),
                    (scopes[4], "secure-[redacted]", "Secure-[redacted]"),
                ]:
                    session.add(FactoryAuditEvent(
                        scope_id=scope.id, event_kind="policy_change", source="agent_teams.update_github_scope",
                        actor_kind="operator", occurred_at=observed, action_outcome="applied",
                        context_snapshot={"scope_changed_fields": ["repo_name"]},
                        before_values={"repo_name": before}, after_values={"repo_name": after},
                    ))
                session.add_all(GithubMilestoneWait(
                    scope_id=scope.id, issue_number=7, milestone_title="v4.5", github_updated_at=observed,
                ) for scope in scopes)
                session.add(GithubMilestoneWait(scope_id=scopes[1].id, issue_number=8, github_updated_at=observed))
                await session.commit()
            if "repository" in await _sqlite_columns(conn, "github_milestone_waits"):
                await conn.execute(text("ALTER TABLE github_milestone_waits DROP COLUMN repository"))
            await conn.commit()

            def interrupt_backfill(_conn, _cursor, statement, _params, _context, _many):
                if statement.startswith("UPDATE github_milestone_waits SET repository"):
                    raise RuntimeError("wait backfill interrupted")

            event.listen(conn.sync_connection, "before_cursor_execute", interrupt_backfill)
            try:
                with pytest.raises(RuntimeError, match="wait backfill interrupted"):
                    await _sqlite_migrate_wait_repositories(conn)
            finally:
                event.remove(conn.sync_connection, "before_cursor_execute", interrupt_backfill)
            await conn.rollback()
            assert "repository" not in await _sqlite_columns(conn, "github_milestone_waits")

            await _run_sqlite_compat_migrations(conn)
            read = text("SELECT scope_id, issue_number, milestone_title, github_updated_at, repository "
                        "FROM github_milestone_waits ORDER BY scope_id, issue_number")
            after = (await conn.execute(read)).all()
            assert [(row.scope_id, row.issue_number, row.milestone_title, row.repository) for row in after] == [
                (scopes[0].id, 7, "v4.5", "first/Repo"),
                (scopes[1].id, 7, "v4.5", "second/repo"),
                (scopes[1].id, 8, None, "second/repo"),
                *((scope.id, 7, "v4.5", None) for scope in scopes[2:]),
            ]
            assert {datetime.fromisoformat(row.github_updated_at) for row in after} == {observed}
            # A later scope change cannot make an unresolved legacy wait provable.
            await conn.execute(text("UPDATE team_github_scopes SET repo_name = 'valid' WHERE id=:scope_id"),
                               {"scope_id": scopes[-1].id})
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(read)).all() == after
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_handoff_deadline_migration_preserves_existing_pending_handoff():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                preset = AgentTeamPreset(name="Existing team")
                session.add(preset)
                await session.flush()
                scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
                session.add(scope)
                await session.flush()
                session.add(GithubWorkItem(scope_id=scope.id, issue_number=7, issue_title="Existing handoff",
                    issue_url="url", github_updated_at=datetime.utcnow(), handoff_state="pending"))
                await session.commit()
            await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN handoff_expires_at"))
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text(
                "SELECT handoff_state, handoff_expires_at FROM github_work_items WHERE issue_number=7"
            ))).one() == ("pending", None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_start_columns_are_added_empty_and_an_older_controller_can_still_write():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    insert = text("INSERT INTO github_work_items (scope_id, issue_number, issue_title, issue_url, github_updated_at, "
                  "issue_type, dispatch_status, approval_round_count, retry_count, active_scope_revision, "
                  "attempt_phase, diagnostic_retry_count, created_at, updated_at) VALUES (1, :number, 't', 'u', "
                  "'2026-12-24', 'code', 'pending', 0, 0, 0, 'implementation', 0, '2026-12-24', '2026-12-24')")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for column in ("first_brief_at", "unstarted_attempt", "dependency_hold", "dependency_checked_at"):
                await conn.execute(text(f"ALTER TABLE github_work_items DROP COLUMN {column}"))
            await conn.execute(insert, {"number": 7})
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            await conn.execute(insert, {"number": 8})  # v4.6 names only the columns it knows
            assert (await conn.execute(text(
                "SELECT issue_number, first_brief_at, unstarted_attempt, dependency_hold, dependency_checked_at "
                "FROM github_work_items ORDER BY issue_number"
            ))).all() == [(7, None, None, None, None), (8, None, None, None, None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_recovery_escalation_timestamp_migration_keeps_legacy_items():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                preset = AgentTeamPreset(name="Existing team")
                session.add(preset)
                await session.flush()
                scope = TeamGithubScope(
                    preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r",
                )
                session.add(scope)
                await session.flush()
                session.add(GithubWorkItem(
                    scope_id=scope.id, issue_number=7, issue_title="Existing escalation",
                    issue_url="url", github_updated_at=datetime.utcnow(),
                    dispatch_status="escalated", escalation_reason="plan_blocked",
                ))
                await session.commit()
            await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN recovery_escalated_at"))
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text(
                "SELECT dispatch_status, escalation_reason, recovery_escalated_at "
                "FROM github_work_items WHERE issue_number=7"
            ))).one() == ("escalated", "plan_blocked", None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dispatch_attempt_migration_preserves_legacy_ref_and_binding():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    legacy_nonce = "0123456789abcdef"
    legacy_ref = f"deck/slot-1/issue-7-{legacy_nonce}"
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                preset = AgentTeamPreset(name="Existing team")
                session.add(preset)
                await session.flush()
                scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
                session.add(scope)
                await session.flush()
                session.add(GithubWorkItem(scope_id=scope.id, issue_number=7, issue_title="Existing attempt",
                    issue_url="url", github_updated_at=datetime.utcnow(),
                    dispatch_nonce=legacy_nonce, dispatch_head_ref=legacy_ref))
                await session.commit()
            await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN dispatch_attempt"))
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text(
                "SELECT dispatch_attempt, dispatch_nonce, dispatch_head_ref FROM github_work_items"
            ))).one() == (0, legacy_nonce, legacy_ref)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_work_item_admission_migration_preserves_history_and_current_uniqueness():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.run_sync(Base.metadata.create_all)
            await conn.commit()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                preset = AgentTeamPreset(name="Existing route")
                session.add(preset)
                await session.flush()
                scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
                session.add(scope)
                await session.commit()
            ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE name='github_work_items'"))
            if "milestone_replaced_at" in ddl:
                ddl = re.sub(r"\n\s*milestone_replaced_at [^\n]*,", "", ddl)
                ddl = ddl[:ddl.rfind(")")] + ", CONSTRAINT uix_scope_issue UNIQUE (scope_id, issue_number))"
            await conn.execute(text("DROP TABLE github_work_items"))
            await conn.execute(text(ddl))
            await conn.execute(text("CREATE INDEX historical_branch_lookup ON github_work_items (dispatch_head_ref)"))
            insert = text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, issue_url, github_updated_at, "
                "dispatch_status, dispatch_head_ref, issue_type, retry_count, approval_round_count, active_scope_revision, "
                "attempt_phase, diagnostic_retry_count, created_at, updated_at) VALUES "
                "(:id, :scope, 5, 'Existing', 'url', CURRENT_TIMESTAMP, :status, 'old/issue-5', 'code', "
                "0, 0, 0, 'implementation', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
            await conn.execute(insert, {"id": 1, "scope": scope.id, "status": "cancelled"})
            await conn.execute(text("INSERT INTO github_maintenance_events "
                "(operation_id, work_item_id, outcome, request_sha256, created_at) "
                "VALUES ('old-deferral', 1, 'deferred', 'test', CURRENT_TIMESTAMP)"))
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(text("SELECT milestone_replaced_at FROM github_work_items WHERE id=1")) is None
            await conn.execute(text("UPDATE github_work_items SET milestone_replaced_at=CURRENT_TIMESTAMP WHERE id=1"))
            await conn.execute(insert, {"id": 2, "scope": scope.id, "status": "pending"})
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("SELECT id, dispatch_status, milestone_replaced_at IS NOT NULL "
                "FROM github_work_items ORDER BY id"))).all() == [(1, "cancelled", 1), (2, "pending", 0)]
            assert await conn.scalar(text("SELECT work_item_id FROM github_maintenance_events")) == 1
            assert await conn.scalar(text("SELECT name FROM sqlite_master WHERE name='historical_branch_lookup'"))
            assert await conn.scalar(text("PRAGMA foreign_keys")) == 1
            assert (await conn.execute(text("PRAGMA foreign_key_check"))).all() == []
            with pytest.raises(IntegrityError):
                await conn.execute(insert, {"id": 3, "scope": scope.id, "status": "pending"})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_team_timer_columns_are_additive_and_repeat_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            expected = {
                "agent_team_presets": ("leader_ack_timeout_seconds", "leader_ack_max_wait_seconds",
                    "mail_request_unanswered_seconds", "github_team_idle_timeout_seconds",
                    "github_publish_summaries_enabled", "github_owner_idle_timeout_seconds", "github_nudge_grace_seconds",
                    "wake_followup_enabled", "wake_followup_delay_seconds",
                    "dispatch_paused", "dispatch_pause_reason", "dispatch_paused_by"),
                "github_approval_requests": ("leader_ack_reminded_at", "leader_activity_extended_at"),
            }
            for table, names in expected.items():
                columns = await _sqlite_columns(conn, table)
                for name in names:
                    if name in columns:
                        await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {name}"))
            await conn.execute(text("INSERT INTO agent_team_presets "
                "(name, description, created_at, updated_at, autonomy_enabled) "
                "VALUES ('Existing wait team', 'Keep this row.', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"))
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            for table, names in expected.items():
                assert set(names) <= await _sqlite_columns(conn, table)
            row = (await conn.execute(text("SELECT description, leader_ack_timeout_seconds, "
                "leader_ack_max_wait_seconds, mail_request_unanswered_seconds, github_team_idle_timeout_seconds, "
                "github_publish_summaries_enabled, github_owner_idle_timeout_seconds, "
                "github_nudge_grace_seconds, wake_followup_enabled, wake_followup_delay_seconds, "
                "dispatch_paused, dispatch_pause_reason, dispatch_paused_by FROM agent_team_presets"))).one()
            assert tuple(row) == ("Keep this row.", None, None, None, None, None, None, None, None, None, 0, None, None)
            await conn.execute(text("UPDATE agent_team_presets SET leader_ack_timeout_seconds=600, "
                "leader_ack_max_wait_seconds=3600, mail_request_unanswered_seconds=60, "
                "github_team_idle_timeout_seconds=30, github_publish_summaries_enabled=0, "
                "github_owner_idle_timeout_seconds=600, github_nudge_grace_seconds=120, "
                "wake_followup_enabled=0, wake_followup_delay_seconds=60"))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("SELECT leader_ack_timeout_seconds, "
                "leader_ack_max_wait_seconds, mail_request_unanswered_seconds, github_team_idle_timeout_seconds, "
                "github_publish_summaries_enabled, github_owner_idle_timeout_seconds, "
                "github_nudge_grace_seconds, wake_followup_enabled, wake_followup_delay_seconds FROM agent_team_presets"))).one() == (
                    600, 3600, 60, 30, 0, 600, 120, 0, 60)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [
    ("supervisor_actor_id", "supervisor_checked_at", "supervisor_next_check_at", "supervisor_note",
     "supervisor_grace_seconds", "supervisor_observed_status"),
    ("supervisor_grace_seconds", "supervisor_observed_status"),
])
async def test_supervisor_columns_migrate_legacy_rows_and_repeat_safely(missing):
    columns = ("supervisor_actor_id", "supervisor_checked_at", "supervisor_next_check_at", "supervisor_note",
               "supervisor_grace_seconds", "supervisor_observed_status")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if "supervisor_actor_id" in missing:
                await conn.execute(text("DROP TABLE agent_team_presets"))
                await conn.execute(text("CREATE TABLE agent_team_presets ("
                    "id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, description VARCHAR, created_by VARCHAR, "
                    "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, autonomy_enabled BOOLEAN NOT NULL, "
                    "leader_slot_id INTEGER, parent_issue_url VARCHAR, backlog_milestone VARCHAR, planned_decisions JSON)"))
            else:
                for column in missing:
                    await conn.execute(text(f"ALTER TABLE agent_team_presets DROP COLUMN {column}"))
            await conn.execute(text("INSERT INTO agent_team_presets "
                "(name, description, created_at, updated_at, autonomy_enabled, leader_slot_id) "
                "VALUES ('Existing', 'Keep this team.', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 99)"))
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            row = (await conn.execute(text("SELECT * FROM agent_team_presets"))).mappings().one()
            assert row["description"] == "Keep this team." and row["leader_slot_id"] == 99
            assert row["autonomy_enabled"] == 0
            assert all(row[column] is None for column in columns)
            await conn.execute(text("UPDATE agent_team_presets SET supervisor_note='Safe note.', supervisor_grace_seconds=60"))
            await _run_sqlite_compat_migrations(conn)
            row = (await conn.execute(text("SELECT supervisor_note, supervisor_grace_seconds FROM agent_team_presets"))).one()
            assert tuple(row) == ("Safe note.", 60)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_coordination_revisions_migrate_without_resetting_quota_or_linkage():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for column in ("policy_revision", "assessment_revision", "last_assessment_token_hash"):
                await conn.execute(text(f"ALTER TABLE github_backlog_coordination DROP COLUMN {column}"))
            await conn.execute(text(
                "INSERT INTO github_backlog_coordination "
                "(scope_id, enabled, issue_numbers, version, generation, request_sequence, "
                "requested_generation, message_id, daily_requests, snapshot_requests, "
                "budget_day, assessments, fallback_seconds, max_daily_requests) VALUES "
                "(1, 1, '[7,8]', 29, 4, 12, 4, 31, 12, 2, '2026-10-04', "
                "'[]', 3600, 24)"
            ))
            before = (await conn.execute(text("SELECT * FROM github_backlog_coordination"))).mappings().one()
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            after = (await conn.execute(text("SELECT * FROM github_backlog_coordination"))).mappings().one()
            assert all(after[key] == value for key, value in before.items())
            assert after["policy_revision"] == 1
            assert after["assessment_revision"] == 0
            assert after["last_assessment_token_hash"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_campaign_columns_migrate_existing_data_and_repeat_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
            for name in ("backlog_milestone", "planned_decisions"):
                if name in columns:
                    await conn.execute(text(f"ALTER TABLE agent_team_presets DROP COLUMN {name}"))
            await conn.execute(text("INSERT INTO agent_team_presets (name, description, created_at, updated_at, autonomy_enabled) "
                                    "VALUES ('Existing', 'Preserve campaign data.', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"))
            await _run_sqlite_compat_migrations(conn)
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
            assert {"backlog_milestone", "planned_decisions"} <= columns
            row = (await conn.execute(text("SELECT description, backlog_milestone, planned_decisions FROM agent_team_presets"))).one()
            assert tuple(row) == ("Preserve campaign data.", None, None)
            await conn.execute(text("UPDATE agent_team_presets SET backlog_milestone='v3.1', planned_decisions='[]'"))
            await _run_sqlite_compat_migrations(conn)
            row = (await conn.execute(text("SELECT backlog_milestone, planned_decisions FROM agent_team_presets"))).one()
            assert tuple(row) == ("v3.1", "[]")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unreadable_ci_columns_preserve_existing_attempts_and_repeat_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for name in ("checks_unavailable_since", "checks_unavailable_reason", "checks_unavailable_head_sha"):
                await conn.execute(text(f"ALTER TABLE github_work_items DROP COLUMN {name}"))
            await conn.execute(text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, issue_url, github_updated_at, "
                "dispatch_status, issue_type, retry_count, approval_round_count, active_scope_revision, "
                "attempt_phase, diagnostic_retry_count, created_at, updated_at) VALUES "
                "(1, 1, 5, 'Existing', 'url', CURRENT_TIMESTAMP, 'verifying', 'code', 7, 2, 1, "
                "'diagnostic', 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            before = (await conn.execute(text("SELECT * FROM github_work_items"))).mappings().one()
            await _run_sqlite_compat_migrations(conn)
            after = (await conn.execute(text("SELECT * FROM github_work_items"))).mappings().one()
            assert all(after[key] == value for key, value in before.items())
            assert after["checks_unavailable_since"] is None and after["checks_unavailable_reason"] is None
            assert after["checks_unavailable_head_sha"] is None
            await conn.execute(text("UPDATE github_work_items SET checks_unavailable_since='2026-10-13 00:00:00', "
                                    "checks_unavailable_reason='api_error', checks_unavailable_head_sha='head' WHERE id=1"))
            await _run_sqlite_compat_migrations(conn)
            row = (await conn.execute(text("SELECT checks_unavailable_since, checks_unavailable_reason, checks_unavailable_head_sha "
                                           "FROM github_work_items WHERE id=1"))).one()
            assert tuple(row) == ("2026-10-13 00:00:00", "api_error", "head")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migrations_repair_misdefined_named_indexes():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX ix_mail_messages_delivery_key"))
            await conn.execute(
                text(
                    "CREATE INDEX ix_mail_messages_delivery_key "
                    "ON mail_messages (id)"
                )
            )
            await conn.execute(
                text(
                    "DROP INDEX uix_github_approval_requests_pending_work_item"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX uix_github_approval_requests_pending_work_item "
                    "ON github_approval_requests (status)"
                )
            )
            await conn.commit()

            await _run_sqlite_compat_migrations(conn)

            mail_index = next(
                row
                for row in (
                    await conn.execute(text("PRAGMA index_list(mail_messages)"))
                ).all()
                if row[1] == "ix_mail_messages_delivery_key"
            )
            approval_index = next(
                row
                for row in (
                    await conn.execute(
                        text("PRAGMA index_list(github_approval_requests)")
                    )
                ).all()
                if row[1] == "uix_github_approval_requests_pending_work_item"
            )
            assert (mail_index[2], mail_index[4]) == (1, 1)
            assert (approval_index[2], approval_index[4]) == (1, 1)
            assert [
                row[2]
                for row in (
                    await conn.execute(
                        text("PRAGMA index_info(ix_mail_messages_delivery_key)")
                    )
                ).all()
            ] == ["delivery_key"]
            assert [
                row[2]
                for row in (
                    await conn.execute(
                        text(
                            "PRAGMA index_info("
                            "uix_github_approval_requests_pending_work_item)"
                        )
                    )
                ).all()
            ] == ["work_item_id"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migration_refuses_index_repair_over_duplicate_data():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX ix_mail_messages_delivery_key"))
            await conn.execute(
                text(
                    "CREATE INDEX ix_mail_messages_delivery_key "
                    "ON mail_messages (delivery_key)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO mail_messages "
                    "(kind, body_markdown, delivery_key, created_at) "
                    "VALUES ('message', 'one', 'duplicate', CURRENT_TIMESTAMP), "
                    "('message', 'two', 'duplicate', CURRENT_TIMESTAMP)"
                )
            )
            await conn.commit()

            with pytest.raises(RuntimeError, match="duplicate constrained rows"):
                await _run_sqlite_compat_migrations(conn)

            assert (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM mail_messages "
                        "WHERE delivery_key = 'duplicate'"
                    )
                )
            ).scalar_one() == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migrations_add_capability_columns_idempotently():
    """A pre-PR0 mail_agent_sessions table gains the three columns, twice over."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE mail_agent_sessions (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        member_id INTEGER NOT NULL,
                        provider VARCHAR NOT NULL,
                        source VARCHAR NOT NULL,
                        session_key VARCHAR NOT NULL,
                        mailbox_status VARCHAR NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            expected = {"capability_token_hash", "bound_pane_pid", "bound_pane_proc_start"}
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                columns = await _sqlite_columns(conn, "mail_agent_sessions")
                assert expected <= columns
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_leader_migration_preserves_legacy_order_once():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN leader_slot_id"))
            await conn.execute(text(
                "INSERT INTO agent_team_presets (id, name, created_at, updated_at, autonomy_enabled) "
                "VALUES (1, 'tied', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
                "(2, 'disabled', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
                "(3, 'empty', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"
            ))
            await conn.execute(text(
                "INSERT INTO agent_team_slots "
                "(id, preset_id, position, display_name, provider, repo_id, repo_path, repo_name, "
                "controlled_language_enabled, launch_mode, enabled, created_at, updated_at) VALUES "
                "(10, 1, 0, 'first', 'codex-cli', 'a', '/a', 'a', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(11, 1, 0, 'second', 'codex-cli', 'b', '/b', 'b', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(20, 2, 0, 'disabled', 'codex-cli', 'c', '/c', 'c', 1, 'plain', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            first = (await conn.execute(text(
                "SELECT leader_slot_id FROM agent_team_presets WHERE id = 1"
            ))).scalar_one()
            assert first == 10
            assert (await conn.execute(text(
                "SELECT leader_slot_id FROM agent_team_presets WHERE id = 2"
            ))).scalar_one() is None
            assert (await conn.execute(text(
                "SELECT leader_slot_id FROM agent_team_presets WHERE id = 3"
            ))).scalar_one() is None
            await conn.execute(text(
                "UPDATE agent_team_presets SET leader_slot_id = 11 WHERE id = 1"
            ))
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text(
                "SELECT leader_slot_id FROM agent_team_presets WHERE id = 1"
            ))).scalar_one() == 11
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migration_backfills_wake_participation_once_without_changing_ids():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(
                "CREATE TABLE mail_agent_sessions ("
                "id INTEGER NOT NULL PRIMARY KEY, member_id INTEGER NOT NULL, "
                "provider VARCHAR NOT NULL, source VARCHAR NOT NULL, "
                "session_key VARCHAR NOT NULL, team_preset_id INTEGER, "
                "team_slot_id INTEGER, mailbox_status VARCHAR NOT NULL, "
                "last_seen_at DATETIME NOT NULL, created_at DATETIME NOT NULL)"
            ))
            await conn.execute(text(
                "INSERT INTO mail_agent_sessions "
                "(id, member_id, provider, source, session_key, team_preset_id, "
                "team_slot_id, mailbox_status, last_seen_at, created_at) VALUES "
                "(11, 1, 'codex-cli', 'mcp', 'mcp:slot', 2, 3, 'connected', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(12, 1, 'codex-cli', 'mcp', 'mcp:repo', NULL, NULL, 'connected', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(13, 1, 'codex-cli', 'hook', 'hook:slot', 2, 3, 'connected', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(14, 1, 'codex-cli', 'observed', 'tmux:%1', 2, 3, 'observed', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.commit()

            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)

            rows = (await conn.execute(text(
                "SELECT id, session_key, wake_enabled FROM mail_agent_sessions ORDER BY id"
            ))).all()
            assert [tuple(row) for row in rows] == [
                (11, "mcp:slot", 1),
                (12, "mcp:repo", 0),
                (13, "hook:slot", 0),
                (14, "tmux:%1", 0),
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migrations_add_pr1_approval_columns_idempotently():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE github_work_items (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE mail_messages (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT
                    )
                    """
                )
            )
            work_item_columns = {
                "ack_approver_member_id",
                "ack_evidence_message_id",
                "dispatch_nonce",
                "ack_enforcement_epoch",
                "ack_approval_round",
                "dispatch_head_ref",
                "dispatch_base_ref",
            }
            message_columns = {"approval_round", "decision", "delivery_key"}
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                assert work_item_columns <= await _sqlite_columns(
                    conn, "github_work_items"
                )
                assert message_columns <= await _sqlite_columns(conn, "mail_messages")
            tables = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'table'"
                        )
                    )
                ).all()
            }
            assert {
                "github_approval_requests",
                "github_attempt_scope_revisions",
            } <= tables
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migration_adds_mail_audience_columns_without_changing_history():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE mail_messages ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "kind VARCHAR NOT NULL, body_markdown VARCHAR NOT NULL, "
                    "created_at DATETIME NOT NULL)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE mail_receipts ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "message_id INTEGER NOT NULL, member_id INTEGER NOT NULL, "
                    "read_at DATETIME, acked_at DATETIME)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO mail_messages "
                    "(id, kind, body_markdown, created_at) "
                    "VALUES (7, 'message', 'historical body', '2024-01-02 03:04:05')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO mail_receipts "
                    "(id, message_id, member_id, read_at, acked_at) "
                    "VALUES (11, 7, 13, '2024-02-03 04:05:06', NULL)"
                )
            )
            await conn.commit()

            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)

            columns = await _sqlite_columns(conn, "mail_messages")
            assert {"audience_type", "audience_id", "sender_type"} <= columns
            assert (
                await conn.execute(
                    text(
                        "SELECT id, kind, body_markdown, audience_type, audience_id, sender_type "
                        "FROM mail_messages WHERE id = 7"
                    )
                )
            ).one() == (7, "message", "historical body", None, None, None)
            assert (
                await conn.execute(
                    text(
                        "SELECT id, message_id, member_id, read_at, acked_at "
                        "FROM mail_receipts WHERE id = 11"
                    )
                )
            ).one() == (11, 7, 13, "2024-02-03 04:05:06", None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migrations_add_pr2_continuation_columns_idempotently():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE team_github_scopes ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "repo_owner VARCHAR NOT NULL)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE github_work_items ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "pr_number INTEGER, retry_count INTEGER NOT NULL, "
                    "dispatch_nonce VARCHAR, status_note VARCHAR)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE github_attempt_scope_revisions ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "work_item_id INTEGER NOT NULL)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO team_github_scopes (id, repo_owner) "
                    "VALUES (1, 'owner')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO github_work_items "
                    "(id, pr_number, retry_count, dispatch_nonce, status_note) "
                    "VALUES (1, 42, 7, '0123456789abcdef', 'preserve me')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO github_attempt_scope_revisions "
                    "(id, work_item_id) VALUES (1, 1)"
                )
            )
            await conn.commit()

            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)

            scope = (
                await conn.execute(
                    text(
                        "SELECT continuation_enabled, max_continuation_revisions, "
                        "max_continuation_failed_heads, max_failed_heads_per_revision, "
                        "max_scope_paths, max_scope_commands, initial_paths_required "
                        "FROM team_github_scopes WHERE id = 1"
                    )
                )
            ).one()
            item = (
                await conn.execute(
                    text(
                        "SELECT active_scope_revision, attempt_phase, "
                        "diagnostic_retry_count, diagnostic_last_verified_sha, "
                        "continuation_nudged_at, continuation_activated_at, "
                        "pr_number, retry_count, dispatch_nonce, status_note, initial_paths_readiness "
                        "FROM github_work_items WHERE id = 1"
                    )
                )
            ).one()

            assert tuple(scope) == (0, 6, 8, 2, 32, 16, 0)
            assert tuple(item) == (
                0,
                "implementation",
                0,
                None,
                None,
                None,
                42,
                7,
                "0123456789abcdef",
                "preserve me",
                None,
            )
            assert "submitted_head_sha" in await _sqlite_columns(
                conn, "github_attempt_scope_revisions"
            )
            assert "submitted_at" in await _sqlite_columns(
                conn, "github_attempt_scope_revisions"
            )
            assert "cancelled_at" in await _sqlite_columns(
                conn, "github_attempt_scope_revisions"
            )
            assert "cancellation_reason" in await _sqlite_columns(
                conn, "github_attempt_scope_revisions"
            )
            assert "recovery_checkpoint_stage" in await _sqlite_columns(
                conn, "github_attempt_scope_revisions"
            )
            assert (
                await conn.execute(
                    text(
                        "SELECT recovery_checkpoint_stage "
                        "FROM github_attempt_scope_revisions WHERE id = 1"
                    )
                )
            ).scalar_one() is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pr1_approval_reconciliation_is_idempotent_and_chooses_no_ambiguous_root():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            statements = [
                """
                CREATE TABLE agent_team_presets (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    autonomy_enabled BOOLEAN DEFAULT 0 NOT NULL
                )
                """,
                """
                CREATE TABLE agent_team_slots (
                    id INTEGER PRIMARY KEY,
                    preset_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    display_name VARCHAR NOT NULL,
                    provider VARCHAR NOT NULL,
                    repo_id VARCHAR NOT NULL,
                    repo_path VARCHAR NOT NULL,
                    repo_name VARCHAR NOT NULL,
                    launch_mode VARCHAR DEFAULT 'plain' NOT NULL,
                    enabled BOOLEAN DEFAULT 1 NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """,
                """
                CREATE TABLE team_github_scopes (
                    id INTEGER PRIMARY KEY,
                    preset_id INTEGER NOT NULL,
                    repo_owner VARCHAR NOT NULL,
                    repo_name VARCHAR NOT NULL
                )
                """,
                """
                CREATE TABLE github_work_items (
                    id INTEGER PRIMARY KEY,
                    scope_id INTEGER NOT NULL,
                    owner_slot_id INTEGER,
                    dispatch_nonce VARCHAR,
                    approval_round_count INTEGER DEFAULT 0 NOT NULL,
                    pr_number INTEGER,
                    retry_requested_at DATETIME,
                    status_note VARCHAR,
                    issue_title VARCHAR,
                    github_updated_at DATETIME
                )
                """,
                """
                CREATE TABLE mail_team_members (
                    id INTEGER PRIMARY KEY,
                    identity_key VARCHAR,
                    repo_id VARCHAR NOT NULL,
                    repo_path VARCHAR NOT NULL,
                    repo_name VARCHAR NOT NULL,
                    display_name VARCHAR NOT NULL,
                    participant_kind VARCHAR DEFAULT 'repo',
                    team_preset_id INTEGER,
                    team_slot_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """,
                """
                CREATE TABLE mail_messages (
                    id INTEGER PRIMARY KEY,
                    thread_root_id INTEGER,
                    kind VARCHAR NOT NULL,
                    sender_member_id INTEGER,
                    recipient_member_id INTEGER,
                    payload JSON,
                    request_status VARCHAR,
                    body_markdown VARCHAR NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """,
            ]
            for statement in statements:
                await conn.execute(text(statement))
            await conn.execute(
                text("INSERT INTO agent_team_presets (id, name) VALUES (1, 'Tizonia')")
            )
            await conn.execute(
                text(
                    "INSERT INTO agent_team_slots "
                    "(id, preset_id, position, display_name, provider, repo_id, "
                    "repo_path, repo_name) VALUES "
                    "(1, 1, 0, 'Leader', 'codex-cli', 'repo', '/tmp/repo', 'repo'), "
                    "(2, 1, 1, 'Owner', 'codex-cli', 'repo', '/tmp/repo', 'repo')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO team_github_scopes "
                    "(id, preset_id, repo_owner, repo_name) VALUES (1, 1, 'o', 'r')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO github_work_items "
                    "(id, scope_id, owner_slot_id, dispatch_nonce, approval_round_count, "
                    "pr_number, retry_requested_at, issue_title, github_updated_at) VALUES "
                    "(1, 1, 2, 'nonce-1', 1, 101, '2026-08-01', 'one', '2026-08-01'), "
                    "(2, 1, 2, 'nonce-2', 1, NULL, '2026-08-02', 'two', '2026-08-02'), "
                    "(3, 1, 2, 'nonce-3', 1, NULL, NULL, 'three', '2026-08-03')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO mail_team_members "
                    "(id, identity_key, repo_id, repo_path, repo_name, display_name, "
                    "team_preset_id, team_slot_id, updated_at) VALUES "
                    "(1, 'slot:old-leader', 'repo', '/tmp/repo', 'repo', "
                    "'Old Leader', 1, 1, '2026-01-01'), "
                    "(2, 'slot:old-owner', 'repo', '/tmp/repo', 'repo', "
                    "'Old Owner', 1, 2, '2026-01-01'), "
                    "(3, 'slot:leader', 'repo', '/tmp/repo', 'repo', "
                    "'Leader', 1, 1, '2026-08-01'), "
                    "(4, 'slot:owner', 'repo', '/tmp/repo', 'repo', "
                    "'Owner', 1, 2, '2026-08-01')"
                )
            )
            payload_one = (
                '{"work_item_id":1,"dispatch_nonce":"nonce-1",'
                '"approval_round":1,"summary":"one"}'
            )
            payload_two = (
                '{"work_item_id":2,"dispatch_nonce":"nonce-2",'
                '"approval_round":1,"summary":"two"}'
            )
            await conn.execute(
                text(
                    "INSERT INTO mail_messages "
                    "(id, thread_root_id, kind, sender_member_id, recipient_member_id, payload, "
                    "request_status, body_markdown) VALUES "
                    "(9, NULL, 'context_request', 2, 1, :payload_one, 'pending', 'old'), "
                    "(10, NULL, 'context_request', 4, 3, :payload_one, 'pending', 'one'), "
                    "(11, 10, 'context_request', 4, 3, :payload_one, 'pending', 'child'), "
                    "(20, NULL, 'context_request', 4, 3, :payload_two, 'pending', 'two-a'), "
                    "(21, NULL, 'context_request', 4, 3, :payload_two, 'pending', 'two-b')"
                ),
                {"payload_one": payload_one, "payload_two": payload_two},
            )
            await conn.commit()

            snapshots = []
            for migration_run in range(2):
                await _run_sqlite_compat_migrations(conn)
                if migration_run == 0:
                    await conn.execute(
                        text(
                            "INSERT INTO mail_messages "
                            "(id, thread_root_id, kind, sender_member_id, "
                            "recipient_member_id, payload, request_status, body_markdown) "
                            "VALUES (30, NULL, 'context_request', 4, 3, :payload, "
                            "'pending', 'post-upgrade generic question')"
                        ),
                        {
                            "payload": (
                                '{"work_item_id":3,"dispatch_nonce":"nonce-3",'
                                '"approval_round":1,"summary":"not approval"}'
                            )
                        },
                    )
                    await conn.commit()
                approvals = (
                    await conn.execute(
                        text(
                            "SELECT work_item_id, owner_member_id, leader_member_id, "
                            "request_message_id, request_fingerprint, status "
                            "FROM github_approval_requests ORDER BY id"
                        )
                    )
                ).all()
                messages = (
                    await conn.execute(
                        text(
                            "SELECT id, request_status FROM mail_messages "
                            "WHERE id IN (9, 10, 11, 20, 21) ORDER BY id"
                        )
                    )
                ).all()
                items = (
                    await conn.execute(
                        text(
                            "SELECT id, retry_requested_at, status_note, issue_title, "
                            "github_updated_at FROM github_work_items ORDER BY id"
                        )
                    )
                ).all()
                snapshots.append((approvals, messages, items))

            assert snapshots[0] == snapshots[1]
            approvals, messages, items = snapshots[0]
            expected_fingerprint = hashlib.sha256(
                json.dumps(
                    {"plan_metadata": {}, "summary": "one"},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            assert approvals == [(1, 4, 3, 10, expected_fingerprint, "pending")]
            assert messages == [
                (9, "pending"),
                (10, "pending"),
                (11, "pending"),
                (20, "superseded"),
                (21, "superseded"),
            ]
            assert items[0][1:] == (None, None, "one", "2026-08-01")
            assert items[1][1] == "2026-08-02"
            assert "submit one fresh approval request" in items[1][2]
            assert items[2][1:] == (None, None, "three", "2026-08-03")
            assert (
                await conn.execute(
                    text(
                        "SELECT request_status FROM mail_messages WHERE id = 30"
                    )
                )
            ).scalar_one() == "pending"

            indexes = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'index'"
                        )
                    )
                ).all()
            }
            assert "ix_mail_messages_delivery_key" in indexes
            assert "uix_github_approval_requests_pending_work_item" in indexes
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_migrations_add_pr2_github_auth_columns_idempotently():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE team_github_scopes (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        repo_owner VARCHAR NOT NULL,
                        repo_name VARCHAR NOT NULL
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO team_github_scopes (repo_owner, repo_name) "
                    "VALUES ('owner', 'repo')"
                )
            )
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                columns = await _sqlite_columns(conn, "team_github_scopes")
                assert {"github_auth_mode", "github_app_installation_id", "review_hold_label"} <= columns
            row = (
                await conn.execute(
                    text(
                        "SELECT github_auth_mode, github_app_installation_id, review_hold_label "
                        "FROM team_github_scopes"
                    )
                )
            ).one()
            assert row == ("unknown", None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_external_actor_credentials_are_preserved_on_migration():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("""CREATE TABLE factory_users (
                id INTEGER PRIMARY KEY, github_login VARCHAR, github_user_id BIGINT, github_avatar_url VARCHAR,
                display_name VARCHAR NOT NULL, role VARCHAR NOT NULL, is_bootstrap BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL, removed_at DATETIME, last_signed_in_at DATETIME
            )"""))
            await conn.execute(text("""INSERT INTO factory_users (id, display_name, role, is_bootstrap, created_at)
                VALUES (1, 'Legacy user', 'admin', 0, CURRENT_TIMESTAMP)"""))
            await conn.execute(text("CREATE TABLE mail_external_actors (id INTEGER PRIMARY KEY, token_hash TEXT)"))
            await conn.execute(text(
                "INSERT INTO mail_external_actors VALUES (1, 'fixture-digest'), (2, 'other-fixture-digest')"
            ))
            await conn.execute(text(
                "CREATE TABLE agent_team_presets (id INTEGER PRIMARY KEY, supervisor_actor_id INTEGER)"
            ))
            await conn.run_sync(AgentTeamSlot.__table__.create, checkfirst=True)
            await conn.execute(text("INSERT INTO agent_team_presets VALUES (1, 1)"))
            row = text(
                "SELECT token_hash, revoked_at, revoked_by, was_bound_as_supervisor, browser_user_id, browser_admission "
                "FROM mail_external_actors ORDER BY id"
            )
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(row)).all() == [
                ("fixture-digest", None, None, 1, None, None), ("other-fixture-digest", None, None, 0, None, None),
            ]
            assert await conn.scalar(text("SELECT browser_actor_admission FROM factory_users WHERE id = 1")) == 0
            await conn.execute(text("UPDATE factory_users SET browser_actor_admission = 3 WHERE id = 1"))
            await conn.execute(text("UPDATE agent_team_presets SET supervisor_actor_id=NULL"))
            await conn.execute(text(
                "UPDATE mail_external_actors SET revoked_at='2026-11-27 12:00:00', revoked_by='fixture-operator' "
                "WHERE id=1"
            ))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(row)).all() == [
                ("fixture-digest", "2026-11-27 12:00:00", "fixture-operator", 1, None, None),
                ("other-fixture-digest", None, None, 0, None, None),
            ]
            assert await conn.scalar(text("SELECT browser_actor_admission FROM factory_users WHERE id = 1")) == 3
            plan = (await conn.execute(text(
                "EXPLAIN QUERY PLAN SELECT id FROM mail_external_actors "
                "WHERE token_hash = :digest AND revoked_at IS NULL"
            ), {"digest": "other-fixture-digest"})).all()
            assert any("SEARCH mail_external_actors USING INDEX ix_mail_external_actors_token_hash" in row[3]
                       for row in plan)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_upgrade_retires_stale_and_excess_browser_actors_without_erasing_history():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    when = datetime(2026, 12, 1)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(FactoryUser.__table__.create)
            await conn.run_sync(MailExternalActor.__table__.create)
            owner_id = await conn.scalar(
                FactoryUser.__table__.insert().values(
                    display_name="Current admission", role="member", browser_actor_admission=1,
                ).returning(FactoryUser.id)
            )
            actor = MailExternalActor.__table__
            await conn.execute(actor.insert(), [
                {
                    "actor_key": f"upgrade-fixture-{index}", "display_name": "Upgrade fixture tab",
                    "token_hash": hashlib.sha256(f"fixture-{index}".encode()).hexdigest(),
                    "browser_user_id": owner_id if index else None,
                    "browser_admission": None if index == 0 else (0 if index == 1 else 1),
                    "created_at": when,
                }
                for index in range(11)
            ])
            await conn.commit()

            await _run_sqlite_compat_migrations(conn)
            states = (await conn.execute(select(actor.c.actor_key, actor.c.revoked_at, actor.c.revoked_by)
                                         .order_by(actor.c.id))).all()
            assert len(states) == 11
            assert {row.actor_key for row in states if row.revoked_at is None} == {
                "upgrade-fixture-0", *(f"upgrade-fixture-{index}" for index in range(3, 11)),
            }
            assert states[1].revoked_by == "system:browser_actor_admission"
            assert states[2].revoked_by == "system:browser_actor_capacity"
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(select(actor.c.actor_key, actor.c.revoked_at, actor.c.revoked_by)
                                       .order_by(actor.c.id))).all() == states
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_scope_defaults_preserve_custom_settings_on_repeat_migration():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("CREATE TABLE team_github_scopes (id INTEGER PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO team_github_scopes VALUES (1)"))
            values = text("SELECT id, merge_check_wait_minutes, effort_extension_cap_minutes, "
                          "effort_extension_cap_percent, max_scope_amendments, max_scope_amendment_requests, "
                          "max_amendment_added_paths, max_companion_paths, "
                          "continuation_allowed_reasons, verifier_roles, size_exclusion_globs, "
                          "other_ready_labels FROM team_github_scopes")
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(values)).one() == (1, 60, 30, 25, 3, 8, 16, 32, None, None, "[]", "[]")
            await conn.execute(text("UPDATE team_github_scopes SET merge_check_wait_minutes=12, "
                                    "effort_extension_cap_minutes=7, effort_extension_cap_percent=10, "
                                    "max_scope_amendments=2, max_scope_amendment_requests=5, "
                                    "max_amendment_added_paths=0, max_companion_paths=12, "
                                    "continuation_allowed_reasons='[]', verifier_roles='[\"verifier\"]', "
                                    "size_exclusion_globs='[\"subprojects/**\"]', other_ready_labels='[\"other-ready\"]'"))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(values)).one() == (
                1, 12, 7, 10, 2, 5, 0, 12, "[]", '["verifier"]', '["subprojects/**"]', '["other-ready"]')
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_review_migration_preserves_legacy_verdicts_kinds_and_snapshots_on_repeat():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("CREATE TABLE team_github_scopes (id INTEGER PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO team_github_scopes VALUES (1)"))
            tables = ("github_head_reviews", "github_revision_reviews")
            for table in tables:
                await conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, "
                                        "work_item_id INTEGER NOT NULL, verdict VARCHAR NOT NULL)"))
                await conn.execute(text(f"INSERT INTO {table} VALUES (1, 7, 'changes_required')"))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("SELECT review_causes FROM team_github_scopes"))).one() == (None,)
            kinds = text("SELECT review_kind FROM github_head_reviews ORDER BY id")
            assert (await conn.execute(kinds)).scalars().all() == ["general"]
            await conn.execute(text(
                "INSERT INTO github_head_reviews (id, work_item_id, verdict, review_kind) VALUES (2, 8, 'accepted', 'security')"
            ))
            await conn.execute(text("INSERT INTO github_head_reviews (id, work_item_id, verdict) VALUES (3, 9, 'accepted')"))
            await conn.execute(text("UPDATE team_github_scopes SET review_causes='[\"Test gap\"]'"))
            for table in tables:
                query = text(f"SELECT verdict, cause, cause_options, corrected_head_sha, regression_test FROM {table} WHERE id=1")
                assert (await conn.execute(query)).one() == ("changes_required", None, None, None, None)
                await conn.execute(text(f"UPDATE {table} SET cause='Test gap', cause_options='[\"Test gap\"]'"))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(kinds)).scalars().all() == ["general", "security", "general"]
            assert (await conn.execute(text("SELECT review_causes FROM team_github_scopes"))).one() == ('["Test gap"]',)
            for table in tables:
                query = text(f"SELECT verdict, cause, cause_options, corrected_head_sha, regression_test FROM {table} WHERE id=1")
                assert (await conn.execute(query)).one() == ("changes_required", "Test gap", '["Test gap"]', None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pr2_base_migration_does_not_invent_historical_attempt_identity():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE team_github_scopes (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        base_ref VARCHAR DEFAULT 'origin/HEAD' NOT NULL
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE github_work_items (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        scope_id INTEGER NOT NULL,
                        dispatch_head_ref VARCHAR
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO team_github_scopes (id, base_ref) "
                    "VALUES (1, 'origin/release')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO github_work_items (id, scope_id, dispatch_head_ref) "
                    "VALUES (1, 1, 'deck/slot-1/issue-1-nonce'), (2, 1, NULL)"
                )
            )

            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)

            rows = (
                await conn.execute(
                    text(
                        "SELECT id, dispatch_base_ref FROM github_work_items "
                        "ORDER BY id"
                    )
                )
            ).all()
            assert rows == [(1, None), (2, None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("agent_team_slots", "capability_tier"),
        ("github_work_items", "issue_difficulty"),
        ("github_work_items", "issue_difficulty_provenance"),
        ("github_work_items", "attention_disposition"),
        ("github_check_run_history", "workflow_run_id"),
    ],
)
async def test_difficulty_fields_are_added_to_legacy_tables(table, column):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, legacy_value VARCHAR)"))
            await conn.execute(text(f"INSERT INTO {table} VALUES (1, 'preserved')"))

            assert column not in await _sqlite_columns(conn, table)
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert column in await _sqlite_columns(conn, table)
            rows = await conn.execute(text(f"SELECT id, legacy_value, {column} FROM {table}"))
            assert rows.all() == [(1, "preserved", None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pr2_workspace_migration_adds_push_token_expiry_idempotently():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE github_workspaces (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT
                    )
                    """
                )
            )

            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)

            assert "push_token_expires_at" in await _sqlite_columns(
                conn,
                "github_workspaces",
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_tier", [None, "medium"])
async def test_rebuild_agent_team_slots_removes_legacy_same_repo_unique_constraint(stored_tier):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE agent_team_presets (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        name VARCHAR NOT NULL
                    )
                    """
                )
            )
            await conn.execute(text("INSERT INTO agent_team_presets (id, name) VALUES (1, 'E2E')"))
            await conn.execute(
                text(
                    """
                    CREATE TABLE agent_team_slots (
                        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                        preset_id INTEGER NOT NULL,
                        position INTEGER NOT NULL,
                        display_name VARCHAR NOT NULL,
                        provider VARCHAR NOT NULL,
                        repo_id VARCHAR NOT NULL,
                        repo_path VARCHAR NOT NULL,
                        repo_name VARCHAR NOT NULL,
                        role VARCHAR,
                        charter VARCHAR,
                        launch_mode VARCHAR NOT NULL,
                        launch_options JSON,
                        enabled BOOLEAN NOT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        UNIQUE (preset_id, repo_id),
                        FOREIGN KEY(preset_id) REFERENCES agent_team_presets (id) ON DELETE CASCADE
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO agent_team_slots (
                        preset_id,
                        position,
                        display_name,
                        provider,
                        repo_id,
                        repo_path,
                        repo_name,
                        launch_mode,
                        enabled,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        1,
                        0,
                        'Planner',
                        'codex-cli',
                        'repo-1',
                        '/home/user/repo',
                        'repo',
                        'plain',
                        1,
                        '2026-06-21 00:00:00',
                        '2026-06-21 00:00:00'
                    )
                    """
                )
            )
            if stored_tier is not None:
                await conn.execute(text("ALTER TABLE agent_team_slots ADD COLUMN capability_tier VARCHAR"))
                await conn.execute(text("UPDATE agent_team_slots SET capability_tier = :tier"), {"tier": stored_tier})
            await conn.commit()

            assert await _sqlite_agent_team_slots_has_unique_preset_repo_index(conn)

            columns = await _sqlite_columns(conn, "agent_team_slots")
            await _sqlite_rebuild_agent_team_slots(conn, columns)

            assert not await _sqlite_agent_team_slots_has_unique_preset_repo_index(conn)
            assert await conn.scalar(text("SELECT capability_tier FROM agent_team_slots")) == stored_tier
            await conn.execute(
                text(
                    """
                    INSERT INTO agent_team_slots (
                        preset_id,
                        position,
                        display_name,
                        provider,
                        repo_id,
                        repo_path,
                        repo_name,
                        launch_mode,
                        enabled,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        1,
                        1,
                        'Reviewer',
                        'codex-cli',
                        'repo-1',
                        '/home/user/repo',
                        'repo',
                        'plain',
                        1,
                        '2026-06-21 00:00:00',
                        '2026-06-21 00:00:00'
                    )
                    """
                )
            )
            count = (
                await conn.execute(text("SELECT COUNT(*) FROM agent_team_slots WHERE repo_id = 'repo-1'"))
            ).scalar_one()
            assert count == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_adds_verification_clock_columns_without_changing_rows():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN verification_head_sha"))
            await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN verification_started_at"))
            await conn.execute(text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, "
                "issue_url, github_updated_at, dispatch_status, issue_type, retry_count, "
                "approval_round_count, active_scope_revision, attempt_phase, diagnostic_retry_count, "
                "created_at, updated_at) VALUES (1, 1, 5, 'guard', 'url', CURRENT_TIMESTAMP, "
                "'verifying', 'code', 0, 1, 0, 'implementation', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                columns = await _sqlite_columns(conn, "github_work_items")
                assert {"verification_head_sha", "verification_started_at"} <= columns
                row = (await conn.execute(text(
                    "SELECT dispatch_status, verification_head_sha, verification_started_at "
                    "FROM github_work_items WHERE id = 1"))).one()
                assert tuple(row) == ("verifying", None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_v37_rollback_comparison_refuses_divergent_leader_assignments():
    """V37: a restored legacy copy must not silently reinterpret explicit authority.

    The documented rollback procedure records each explicit assignment against
    the legacy (position, id) resolver before downgrade. A restored legacy copy
    recomputes assignments through that resolver. Equal references are
    representable; any difference or unrepresentable assignment refuses the
    ordinary downgrade.
    """

    async def authority_references(conn):
        rows = (await conn.execute(text(
            "SELECT p.id, p.leader_slot_id, "
            "(SELECT s.id FROM agent_team_slots s WHERE s.preset_id = p.id AND s.enabled = 1 "
            " ORDER BY s.position, s.id LIMIT 1) AS legacy_id FROM agent_team_presets p"
        ))).all()
        return {row.id: (row.leader_slot_id, row.legacy_id) for row in rows}

    async def build(upgraded: bool):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        conn = await engine.connect()
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN leader_slot_id"))
        await conn.execute(text(
            "INSERT INTO agent_team_presets (id, name, created_at, updated_at, autonomy_enabled) "
            "VALUES (1, 'representable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
            "(2, 'divergent', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
            "(3, 'unrepresentable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"
        ))
        await conn.execute(text(
            "INSERT INTO agent_team_slots "
            "(id, preset_id, position, display_name, provider, repo_id, repo_path, repo_name, "
            "controlled_language_enabled, launch_mode, enabled, created_at, updated_at) VALUES "
            "(10, 1, 0, 'first', 'codex-cli', 'a', '/a', 'a', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
            "(11, 1, 1, 'second', 'codex-cli', 'b', '/b', 'b', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
            "(20, 2, 0, 'first', 'codex-cli', 'c', '/c', 'c', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
            "(21, 2, 1, 'second', 'codex-cli', 'd', '/d', 'd', 1, 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
            "(30, 3, 0, 'first', 'codex-cli', 'e', '/e', 'e', 1, 'plain', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        await conn.commit()
        await _run_sqlite_compat_migrations(conn)
        if upgraded:
            # Record explicit assignments as the rollback procedure requires.
            await conn.execute(text(
                "UPDATE agent_team_presets SET leader_slot_id = 21 WHERE id = 2"
            ))
            await conn.execute(text(
                "UPDATE agent_team_presets SET leader_slot_id = 30 WHERE id = 3"
            ))
            await conn.commit()
        refs = await authority_references(conn)
        await conn.close()
        return engine, refs

    upgraded_engine, upgraded = await build(True)
    restored_engine, restored = await build(False)
    try:
        assert upgraded[1] == (10, 10)
        assert upgraded[2] == (21, 20)
        assert upgraded[3] == (30, None)
        # The restored legacy copy recomputes every assignment through the legacy resolver.
        assert restored[1] == (10, 10)
        assert restored[2] == (20, 20)
        assert restored[3] == (None, None)
        representable = sorted(
            preset_id for preset_id, (explicit, _) in upgraded.items()
            if explicit is not None and restored[preset_id][0] == explicit
        )
        refused = sorted(
            preset_id for preset_id, (explicit, _) in upgraded.items()
            if restored[preset_id][0] != explicit
        )
        assert representable == [1]
        assert refused == [2, 3]
    finally:
        await upgraded_engine.dispose()
        await restored_engine.dispose()



async def _v37_seed_authority_records(conn, *, divergent: bool):
    presets = [(1, "representable", 1)]
    slots = [
        (10, 1, 0, 1), (11, 1, 1, 1),
    ]
    if divergent:
        presets += [(2, "divergent", 1), (3, "unrepresentable", 0)]
        slots += [(20, 2, 0, 1), (21, 2, 1, 1), (30, 3, 0, 0)]
    for preset_id, name, enabled in presets:
        await conn.execute(text(
            "INSERT INTO agent_team_presets (id, name, created_at, updated_at, autonomy_enabled, leader_slot_id) "
            "VALUES (:id, :name, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1, "
            " CASE WHEN :id = 1 THEN 10 WHEN :id = 2 THEN 21 ELSE 30 END)"
        ), {"id": preset_id, "name": name})
    for slot_id, preset_id, position, enabled in slots:
        await conn.execute(text(
            "INSERT INTO agent_team_slots (id, preset_id, position, display_name, provider, repo_id, repo_path, "
            "repo_name, launch_mode, enabled, created_at, updated_at) VALUES "
            "(:id, :preset_id, :position, :name, 'codex-cli', :repo, :path, :repo, 'plain', :enabled, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {"id": slot_id, "preset_id": preset_id, "position": position, "name": f"slot-{slot_id}",
            "repo": f"repo-{slot_id}", "path": f"/{slot_id}", "enabled": enabled})
    for member_id, name in ((7, "owner-member"), (8, "leader-member")):
        await conn.execute(text(
            "INSERT INTO mail_team_members (id, identity_key, repo_id, repo_path, repo_name, display_name, "
            "participant_kind, team_preset_id, team_slot_id, created_at, updated_at) VALUES (:id, :key, 'repo-10', '/10', 'repo-10', :name, "
            "'team_slot', 1, :slot, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {"id": member_id, "key": f"slot:{member_id}", "name": name, "slot": 11 if member_id == 7 else 10})
    for session_id, member_id in ((21, 7), (22, 8)):
        await conn.execute(text(
            "INSERT INTO mail_agent_sessions (id, member_id, provider, source, session_key, wake_enabled, "
            "mailbox_status, last_seen_at, team_preset_id, team_slot_id, bound_pane_pid, "
            "bound_pane_proc_start, capability_token_hash, created_at) VALUES (:id, :member, 'codex-cli', 'mcp', :key, 1, "
            "'connected', CURRENT_TIMESTAMP, 1, :slot, :pane, '1', :cap, CURRENT_TIMESTAMP)"
        ), {"id": session_id, "member": member_id, "key": f"mcp:{session_id}",
            "slot": 11 if member_id == 7 else 10, "pane": 1000 + session_id,
            "cap": f"test-cap-{session_id}"})
    await conn.execute(text(
        "INSERT INTO agent_pane_bindings (pane_pid, pane_proc_start, slot_id, preset_id, created_at) VALUES "
        "(1021, '1', 11, 1, CURRENT_TIMESTAMP), (1022, '1', 10, 1, CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO team_github_scopes (id, preset_id, repo_owner, repo_name, repo_path, dispatch_label, "
        "design_label, merge_policy, github_auth_mode, base_ref, max_approval_rounds, max_concurrent_dispatched, "
        "max_verification_retries, max_auto_merges_per_day, max_build_parallelism, builds_out_of_tree, "
        "continuation_enabled, max_continuation_revisions, max_continuation_failed_heads, "
        "max_failed_heads_per_revision, max_scope_paths, max_scope_commands, enabled, created_at, updated_at) "
        "VALUES (1, 1, 'example', 'repo-10', '/10', 'ready', 'design', 'human', 'ambient', 'origin/main', 3, 1, 1, 0, 1, 0, "
        "0, 6, 8, 2, 32, 16, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, issue_url, github_updated_at, "
        "issue_type, dispatch_status, attempt_phase, owner_slot_id, handoff_target_slot_id, ack_approver_member_id, "
        "ack_evidence_message_id, ack_approval_round, ack_enforcement_epoch, "
        "active_scope_revision, approval_round_count, retry_count, diagnostic_retry_count, dispatch_nonce, "
        "created_at, updated_at) "
        "VALUES (1, 1, 7, 'title', 'https://example.invalid/7', CURRENT_TIMESTAMP, 'code', "
        "'verifying', 'implementation', 11, 10, 8, 102, 1, 1, 0, 1, 0, 0, 'fixture-nonce', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO github_workspaces (id, scope_id, path, kind, dispatchable, enabled, leased_item_id, lease_token, "
        "leased_owner_pid, leased_owner_proc_start, push_token_expires_at, leased_at, released_at, "
        "created_at, updated_at) VALUES (1, 1, '/work/1', 'worktree', 1, 1, 1, 'fixture-lease-token', "
        "2001, '1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO mail_messages (id, kind, sender_member_id, recipient_member_id, subject, body_markdown, "
        "created_at) VALUES (100, 'question', 7, 8, 'Plan', 'Fixture plan', CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO github_approval_requests (id, work_item_id, request_kind, dispatch_nonce, approval_round, "
        "owner_member_id, leader_member_id, request_fingerprint, status, request_message_id, decision_message_id, scope_revision_id, "
        "created_at) VALUES (1, 1, 'initial_plan', 'fixture-nonce', 1, 7, 8, 'fixture-fingerprint', 'pending', 100, 102, 1, "
        "CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO mail_messages (id, kind, sender_member_id, recipient_member_id, subject, body_markdown, "
        "created_at) VALUES (101, 'continuation_request', 8, 7, 'Continuation', 'Fixture continuation request', "
        "CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO mail_messages (id, thread_root_id, kind, sender_member_id, recipient_member_id, subject, "
        "body_markdown, approval_round, decision, delivery_key, payload, created_at) "
        "VALUES (102, 100, 'answer', 8, 7, 'ACK', "
        "'Leader ACK evidence', 1, 'approved', 'github-approval:1:decision', "
        "'{\"approval_request_id\": 1}', CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO github_approval_requests (id, work_item_id, request_kind, dispatch_nonce, approval_round, "
        "owner_member_id, leader_member_id, request_fingerprint, status, request_message_id, scope_revision_id, "
        "created_at) VALUES (2, 1, 'continuation', 'fixture-nonce', 2, 7, 8, 'fixture-continuation-fingerprint', "
        "'approved', 101, 2, CURRENT_TIMESTAMP)"
    ))
    await conn.execute(text(
        "INSERT INTO github_attempt_scope_revisions (id, work_item_id, dispatch_nonce, revision, owner_slot_id, "
        "owner_member_id, phase, execution_target, summary, allowed_paths, allowed_actions, allowed_commands, "
        "prohibited_actions, tool_fallbacks, baseline_head_sha, baseline_tree_sha, originating_escalation_reason, "
        "expected_workspace_id, expected_lease_token_hash, max_failed_heads, failed_head_count, status, "
        "delivery_attempt_count, approval_request_id, created_at) "
        "VALUES (1, 1, 'fixture-nonce', 0, 11, 7, 'implementation', '/work/1', 'fixture summary', '[]', '[]', '[]', "
        "'[]', '{}', :head, :tree, 'fixture', 1, 'fixture-hash', 2, 0, 'active', 0, 1, CURRENT_TIMESTAMP)"
    ), {"head": "a" * 40, "tree": "b" * 40})
    await conn.execute(text(
        "INSERT INTO github_attempt_scope_revisions (id, work_item_id, dispatch_nonce, revision, owner_slot_id, "
        "owner_member_id, phase, execution_target, summary, allowed_paths, allowed_actions, allowed_commands, "
        "prohibited_actions, tool_fallbacks, baseline_head_sha, baseline_tree_sha, originating_escalation_reason, "
        "expected_workspace_id, expected_lease_token_hash, max_failed_heads, failed_head_count, status, "
        "delivery_attempt_count, approval_request_id, created_at) "
        "VALUES (2, 1, 'fixture-nonce', 1, 11, 7, 'implementation', '/work/1', 'fixture continuation summary', "
        "'[]', '[]', '[]', '[]', '{}', :head, :tree, 'fixture-continuation', 1, 'fixture-hash', 2, 0, 'completed', "
        "0, 2, CURRENT_TIMESTAMP)"
    ), {"head": "c" * 40, "tree": "d" * 40})
    await conn.commit()


_V37_QUIESCENCE_SQL = (
    "SELECT "
    "(SELECT COUNT(*) FROM agent_team_presets WHERE autonomy_enabled != 0) + "
    "(SELECT COUNT(*) FROM github_work_items WHERE dispatch_status IN "
    "('dispatched', 'verifying', 'review', 'retry_requested')) + "
    "(SELECT COUNT(*) FROM github_workspaces WHERE leased_item_id IS NOT NULL OR lease_token IS NOT NULL OR leased_owner_pid IS NOT NULL OR leased_owner_proc_start IS NOT NULL OR push_token_expires_at IS NOT NULL OR (leased_at IS NOT NULL AND released_at IS NULL)) + "
    "(SELECT COUNT(*) FROM github_approval_requests WHERE status = 'pending') + "
    "(SELECT COUNT(*) FROM github_attempt_scope_revisions WHERE status NOT IN ('completed', 'cancelled'))"
)


async def _v37_quiesce_and_verify(conn):
    """Execute the documented pre-downgrade quiescence procedure."""
    await conn.execute(text("UPDATE agent_team_presets SET autonomy_enabled = 0"))
    await conn.execute(text(
        "UPDATE github_work_items SET dispatch_status = 'completed', attempt_phase = 'completed'"
    ))
    await conn.execute(text(
        "UPDATE github_workspaces SET leased_item_id = NULL, lease_token = NULL, "
        "leased_owner_pid = NULL, leased_owner_proc_start = NULL, push_token_expires_at = NULL, "
        "leased_at = NULL, released_at = CURRENT_TIMESTAMP"
    ))
    await conn.execute(text("UPDATE github_approval_requests SET status = 'approved'"))
    await conn.execute(text("UPDATE github_attempt_scope_revisions SET status = 'completed'"))
    await conn.commit()
    remaining = (await conn.execute(text(_V37_QUIESCENCE_SQL))).scalar_one()
    # Close the read snapshot, then verify no writer transaction remains open.
    await conn.rollback()
    assert remaining == 0
    assert not conn.in_transaction()


async def _v37_authority_references(conn):
    async def rows(sql):
        return [dict(row) for row in (await conn.execute(text(sql))).mappings().all()]

    columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
    explicit = None
    if "leader_slot_id" in columns:
        explicit = {row[0]: row[1] for row in (await conn.execute(text(
            "SELECT id, leader_slot_id FROM agent_team_presets ORDER BY id"
        ))).all()}
    return {
        "presets": await rows("SELECT id, name, autonomy_enabled FROM agent_team_presets ORDER BY id"),
        "slots": await rows("SELECT id, preset_id, position, enabled FROM agent_team_slots ORDER BY id"),
        "members": await rows("SELECT id, identity_key, display_name, participant_kind, team_preset_id, team_slot_id "
                              "FROM mail_team_members ORDER BY id"),
        "sessions": await rows("SELECT id, member_id, provider, source, session_key, mailbox_status, team_preset_id, team_slot_id, bound_pane_pid, bound_pane_proc_start, capability_token_hash "
                               "FROM mail_agent_sessions ORDER BY id"),
        "pane_bindings": await rows("SELECT pane_pid, pane_proc_start, slot_id, preset_id FROM agent_pane_bindings ORDER BY pane_pid"),
        "items": await rows("SELECT id, scope_id, dispatch_status, attempt_phase, owner_slot_id, "
                            "handoff_target_slot_id, ack_approver_member_id, active_scope_revision, "
                            "approval_round_count, dispatch_nonce FROM github_work_items ORDER BY id"),
        "workspaces": await rows("SELECT id, scope_id, leased_item_id, lease_token, leased_owner_pid, leased_owner_proc_start, "
                                 "push_token_expires_at, leased_at, released_at FROM github_workspaces ORDER BY id"),
        "approval_requests": await rows(
            "SELECT id, work_item_id, request_kind, approval_round, owner_member_id, leader_member_id, "
            "request_fingerprint, status, request_message_id, scope_revision_id, dispatch_nonce "
            "FROM github_approval_requests ORDER BY id"),
        "revisions": await rows(
            "SELECT id, work_item_id, revision, owner_slot_id, owner_member_id, phase, execution_target, "
            "baseline_head_sha, baseline_tree_sha, expected_workspace_id, expected_lease_token_hash, status, "
            "dispatch_nonce, approval_request_id FROM github_attempt_scope_revisions ORDER BY id"),
        "legacy": await rows(
            "SELECT p.id, (SELECT s.id FROM agent_team_slots s WHERE s.preset_id = p.id AND s.enabled = 1 "
            " ORDER BY s.position, s.id LIMIT 1) AS legacy_id FROM agent_team_presets p ORDER BY p.id"),
        "explicit": explicit,
    }


@pytest.mark.asyncio
async def test_v37_downgrade_rehearsal_quiesces_and_validates_representable_restored_copy(tmp_path):
    """V37: documented rehearsal on a restored disposable backup, representable case.

    Architecture contract line 328: pause automation, quiesce attempts,
    approvals, revisions and leases, stop relevant writers, back up, then
    validate the downgrade on a restored copy against every authority
    reference. The user database is never used or downgraded.
    """
    import shutil

    upgraded_path = tmp_path / "upgraded.db"
    backup_path = tmp_path / "upgraded.backup.db"
    restored_path = tmp_path / "restored.db"

    engine = create_async_engine(f"sqlite+aiosqlite:///{upgraded_path}")
    async with engine.connect() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _v37_seed_authority_records(conn, divergent=False)
        # Pause automation, quiesce all work, and verify the quiescence
        # predicates before the backup is taken.
        await _v37_quiesce_and_verify(conn)
        recorded = await _v37_authority_references(conn)
    # Stop relevant writers before the backup.
    await engine.dispose()
    source_digest = hashlib.sha256(upgraded_path.read_bytes()).hexdigest()

    shutil.copy(upgraded_path, backup_path)
    shutil.copy(backup_path, restored_path)

    restored_engine = create_async_engine(f"sqlite+aiosqlite:///{restored_path}")
    try:
        async with restored_engine.connect() as conn:
            before = await _v37_authority_references(conn)
            # Pre-mutation gate: the assignment must match the legacy resolver.
            assert before["explicit"] == {1: 10}
            assert before["legacy"][0]["legacy_id"] == 10
            refused = [
                preset_id for preset_id, explicit in before["explicit"].items()
                if next(row["legacy_id"] for row in before["legacy"] if row["id"] == preset_id) != explicit
            ]
            assert refused == []
            # The rehearsal proceeds only for representable assignments.
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN leader_slot_id"))
            await conn.commit()
            after = await _v37_authority_references(conn)
        for key in ("presets", "slots", "members", "sessions", "pane_bindings", "items", "workspaces",
                    "approval_requests", "revisions", "legacy"):
            assert after[key] == recorded[key], key
    finally:
        await restored_engine.dispose()

    # The upgraded source database keeps its hash and its explicit column.
    assert hashlib.sha256(upgraded_path.read_bytes()).hexdigest() == source_digest


@pytest.mark.asyncio
async def test_v37_rehearsal_refuses_divergent_and_unrepresentable_before_downgrade_mutation(tmp_path):
    """V37: the rehearsal stops before any downgrade mutation when refused."""
    import shutil

    upgraded_path = tmp_path / "upgraded-divergent.db"
    backup_path = tmp_path / "upgraded-divergent.backup.db"
    restored_path = tmp_path / "restored-divergent.db"

    engine = create_async_engine(f"sqlite+aiosqlite:///{upgraded_path}")
    async with engine.connect() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _v37_seed_authority_records(conn, divergent=True)
        await _v37_quiesce_and_verify(conn)
    await engine.dispose()

    shutil.copy(upgraded_path, backup_path)
    shutil.copy(backup_path, restored_path)

    restored_engine = create_async_engine(f"sqlite+aiosqlite:///{restored_path}")
    try:
        async with restored_engine.connect() as conn:
            before = await _v37_authority_references(conn)
            refused = [
                preset_id for preset_id, explicit in before["explicit"].items()
                if next(row["legacy_id"] for row in before["legacy"] if row["id"] == preset_id) != explicit
            ]
            assert refused == [2, 3]
            if not refused:
                # The rehearsal mutates only after a clean refusal check.
                await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN leader_slot_id"))
                await conn.commit()
            # Refusal stopped the rehearsal before the downgrade mutation.
            columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
            assert "leader_slot_id" in columns
            unchanged = await _v37_authority_references(conn)
            assert unchanged == before
    finally:
        await restored_engine.dispose()


@pytest.mark.asyncio
async def test_v17_migration_preserves_authority_identities_and_resolves_consumers():
    """V17: real migration preserves every authority identity for real consumers.

    Covers tied positions, a disabled first slot with an enabled successor,
    all-disabled and empty rosters, missing and foreign assignments, repeated
    startup, and a real Python consumer read after migration.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.services.agent_team_service import agent_team_service

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN leader_slot_id"))
            await conn.execute(text(
                "INSERT INTO agent_team_presets (id, name, created_at, updated_at, autonomy_enabled) VALUES "
                "(1, 'tied', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
                "(2, 'disabled-first', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
                "(3, 'all-disabled', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0), "
                "(4, 'empty', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"
            ))
            await conn.execute(text(
                "INSERT INTO agent_team_slots (id, preset_id, position, display_name, provider, repo_id, "
                "repo_path, repo_name, launch_mode, enabled, created_at, updated_at) VALUES "
                "(10, 1, 0, 'tied-a', 'codex-cli', 'a', '/a', 'a', 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(11, 1, 0, 'tied-b', 'codex-cli', 'b', '/b', 'b', 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(20, 2, 0, 'disabled-first', 'codex-cli', 'c', '/c', 'c', 'plain', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(21, 2, 1, 'enabled-successor', 'codex-cli', 'd', '/d', 'd', 'plain', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(30, 3, 0, 'off', 'codex-cli', 'e', '/e', 'e', 'plain', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            # Full authority records attached to the tied team.
            await conn.execute(text(
                "INSERT INTO mail_team_members (id, identity_key, repo_id, repo_path, repo_name, display_name, "
                "participant_kind, team_preset_id, team_slot_id, created_at, updated_at) VALUES "
                "(7, 'slot:7', 'a', '/a', 'a', 'owner-member', 'team_slot', 1, 11, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(8, 'slot:8', 'a', '/a', 'a', 'leader-member', 'team_slot', 1, 10, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO mail_agent_sessions (id, member_id, provider, source, session_key, wake_enabled, "
                "mailbox_status, last_seen_at, team_preset_id, team_slot_id, bound_pane_pid, bound_pane_proc_start, capability_token_hash, created_at) VALUES "
                "(21, 7, 'codex-cli', 'mcp', 'mcp:21', 1, 'connected', CURRENT_TIMESTAMP, 1, 11, 1001, '1', "
                "'test-cap-owner', CURRENT_TIMESTAMP), "
                "(22, 8, 'codex-cli', 'mcp', 'mcp:22', 1, 'connected', CURRENT_TIMESTAMP, 1, 10, 1002, '1', "
                "'test-cap-leader', CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO agent_pane_bindings (pane_pid, pane_proc_start, slot_id, preset_id, created_at) VALUES "
                "(1001, '1', 11, 1, CURRENT_TIMESTAMP), (1002, '1', 10, 1, CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO team_github_scopes (id, preset_id, repo_owner, repo_name, repo_path, dispatch_label, "
                "design_label, merge_policy, github_auth_mode, base_ref, max_approval_rounds, "
                "max_concurrent_dispatched, max_verification_retries, max_auto_merges_per_day, "
                "max_build_parallelism, builds_out_of_tree, continuation_enabled, max_continuation_revisions, "
                "max_continuation_failed_heads, max_failed_heads_per_revision, max_scope_paths, "
                "max_scope_commands, enabled, created_at, updated_at) "
                "VALUES (1, 1, 'example', 'a', '/a', 'ready', 'design', 'human', 'ambient', 'origin/main', "
                "3, 1, 1, 0, 1, 0, 0, 6, 8, 2, 32, 16, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, issue_url, "
                "github_updated_at, issue_type, dispatch_status, attempt_phase, owner_slot_id, "
                "handoff_target_slot_id, ack_approver_member_id, active_scope_revision, approval_round_count, "
                "retry_count, diagnostic_retry_count, created_at, updated_at) "
                "VALUES (1, 1, 7, 'title', 'https://example.invalid/7', CURRENT_TIMESTAMP, 'code', "
                "'verifying', 'implementation', 10, 11, 7, 0, 1, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO github_workspaces (id, scope_id, path, kind, dispatchable, enabled, leased_item_id, "
                "lease_token, created_at, updated_at) VALUES "
                "(1, 1, '/work/1', 'worktree', 1, 1, 1, 'active-lease', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "(2, 1, '/work/2', 'worktree', 1, 1, NULL, 'residual-lease', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO github_approval_requests (id, work_item_id, request_kind, dispatch_nonce, "
                "approval_round, owner_member_id, leader_member_id, request_fingerprint, status, created_at) VALUES "
                "(1, 1, 'initial', 'v17-nonce', 1, 7, 8, 'v17-pending', 'pending', CURRENT_TIMESTAMP), "
                "(2, 1, 'initial', 'v17-nonce-2', 1, 7, 8, 'v17-approved', 'approved', CURRENT_TIMESTAMP)"
            ))
            await conn.execute(text(
                "INSERT INTO github_attempt_scope_revisions (id, work_item_id, dispatch_nonce, revision, "
                "owner_slot_id, owner_member_id, phase, execution_target, summary, allowed_paths, allowed_actions, "
                "allowed_commands, prohibited_actions, tool_fallbacks, baseline_head_sha, baseline_tree_sha, "
                "originating_escalation_reason, expected_workspace_id, expected_lease_token_hash, max_failed_heads, "
                "failed_head_count, status, delivery_attempt_count, created_at) "
                "VALUES (1, 1, 'v17-nonce', 0, 10, 7, 'implementation', '/work/1', 'v17 revision', '[]', '[]', "
                "'[]', '[]', '{}', :head, :tree, 'fixture', 1, 'v17-hash', 2, 0, 'active', 0, CURRENT_TIMESTAMP)"
            ), {"head": "a" * 40, "tree": "b" * 40})
            await conn.commit()

            before = await _v37_authority_references(conn)
            assert before["explicit"] is None

            await _run_sqlite_compat_migrations(conn)
            after = await _v37_authority_references(conn)

            # Every authority identity survives the real migration unchanged.
            for key in ("presets", "slots", "members", "sessions", "pane_bindings", "items", "workspaces",
                        "approval_requests", "revisions"):
                assert after[key] == before[key], key

            # Assignments: tied picks the lower id, a disabled first slot defers to
            # its enabled successor, all-disabled and empty rosters stay unassigned.
            assert after["explicit"] == {1: 10, 2: 21, 3: None, 4: None}
            assert [row["legacy_id"] for row in after["legacy"]] == [10, 21, None, None]

            # Repeated startup preserves explicit and invalid assignments without
            # overwriting them through the legacy resolver.
            await conn.execute(text("UPDATE agent_team_presets SET leader_slot_id = 11 WHERE id = 1"))
            await conn.execute(text("UPDATE agent_team_presets SET leader_slot_id = 999999 WHERE id = 4"))
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            again = await _v37_authority_references(conn)
            assert again["explicit"] == {1: 11, 2: 21, 3: None, 4: 999999}
            for key in ("members", "sessions", "pane_bindings", "items", "workspaces", "approval_requests", "revisions"):
                assert again[key] == before[key], key

        # Real Python consumer: the service read surfaces the explicit assignment.
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            preset_one = await agent_team_service.get_preset(session, 1)
            assert preset_one.leader_slot_id == 11
            preset_four = await agent_team_service.get_preset(session, 4)
            assert preset_four.leader_slot_id == 999999
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compat_adds_merge_wait_clock_without_changing_rows():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            columns = await _sqlite_columns(conn, "github_work_items")
            for column in ("merge_wait_head_sha", "merge_wait_started_at"):
                if column in columns:
                    await conn.execute(text(f"ALTER TABLE github_work_items DROP COLUMN {column}"))
            await conn.execute(text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, "
                "issue_url, github_updated_at, dispatch_status, issue_type, retry_count, "
                "approval_round_count, active_scope_revision, attempt_phase, diagnostic_retry_count, "
                "created_at, updated_at) VALUES (1, 1, 5, 'guard', 'url', CURRENT_TIMESTAMP, "
                "'ready_for_review', 'code', 2, 1, 0, 'implementation', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                columns = await _sqlite_columns(conn, "github_work_items")
                assert {"merge_wait_head_sha", "merge_wait_started_at"} <= columns
                row = (await conn.execute(text(
                    "SELECT dispatch_status, retry_count, merge_wait_head_sha, merge_wait_started_at "
                    "FROM github_work_items WHERE id = 1"))).one()
                assert tuple(row) == ("ready_for_review", 2, None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_input_wait_latch_migrates_without_changing_pane_identity():
    columns = ("waiting_input_reason", "waiting_input_started_at", "waiting_input_observed_at", "waiting_input_notice_id")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE agent_pane_bindings"))
            await conn.execute(text("CREATE TABLE agent_pane_bindings (id INTEGER PRIMARY KEY, pane_pid INTEGER NOT NULL, "
                "pane_proc_start VARCHAR NOT NULL, slot_id INTEGER, preset_id INTEGER, tmux_target VARCHAR, "
                "created_at DATETIME NOT NULL, UNIQUE(pane_pid, pane_proc_start))"))
            await conn.execute(text("INSERT INTO agent_pane_bindings (id, pane_pid, pane_proc_start, slot_id, preset_id, created_at) "
                                    "VALUES (1, 41000, '27', NULL, NULL, CURRENT_TIMESTAMP)"))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                assert set(columns) <= await _sqlite_columns(conn, "agent_pane_bindings")
                row = (await conn.execute(text("SELECT pane_pid, pane_proc_start, waiting_input_reason, "
                    "waiting_input_started_at, waiting_input_observed_at, waiting_input_notice_id FROM agent_pane_bindings WHERE id = 1"))).one()
                assert tuple(row) == (41000, "27", None, None, None, None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_opencode_wait_fence_columns_are_additive_and_keep_existing_waits():
    # #732: the OpenCode wait fence adds two columns; legacy rows and existing waits are untouched.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE agent_pane_bindings"))
            await conn.execute(text("CREATE TABLE agent_pane_bindings (id INTEGER PRIMARY KEY, pane_pid INTEGER NOT NULL, "
                "pane_proc_start VARCHAR NOT NULL, slot_id INTEGER, preset_id INTEGER, tmux_target VARCHAR, "
                "created_at DATETIME NOT NULL, waiting_input_reason VARCHAR, waiting_input_started_at DATETIME, "
                "waiting_input_observed_at DATETIME, waiting_input_notice_id INTEGER, UNIQUE(pane_pid, pane_proc_start))"))
            await conn.execute(text("INSERT INTO agent_pane_bindings (id, pane_pid, pane_proc_start, slot_id, preset_id, created_at, "
                "waiting_input_reason, waiting_input_started_at, waiting_input_observed_at) VALUES (1, 41000, '27', 3, 7, "
                "CURRENT_TIMESTAMP, 'question', '2026-11-13 08:00:00.000000', '2026-11-13 08:00:01.000000')"))
            before = (await conn.execute(text("SELECT * FROM agent_pane_bindings WHERE id = 1"))).mappings().one()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                assert {"opencode_wait_generation", "opencode_wait_uncertain"} <= await _sqlite_columns(conn, "agent_pane_bindings")
                after = (await conn.execute(text("SELECT * FROM agent_pane_bindings WHERE id = 1"))).mappings().one()
                assert all(after[key] == value for key, value in before.items())
                assert (after["opencode_wait_generation"], after["opencode_wait_uncertain"]) == (None, 0)
            await conn.execute(text("UPDATE agent_pane_bindings SET opencode_wait_generation = 1763020800000, "
                                    "opencode_wait_uncertain = 1 WHERE id = 1"))
            await _run_sqlite_compat_migrations(conn)
            row = (await conn.execute(text("SELECT opencode_wait_generation, opencode_wait_uncertain "
                                           "FROM agent_pane_bindings WHERE id = 1"))).one()
            assert tuple(row) == (1763020800000, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reminder_columns_preserve_legacy_lease_and_repeat_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for column in ("lease_release_reminder_count", "lease_release_reminder_started_at"):
                await conn.execute(text(f"ALTER TABLE github_workspaces DROP COLUMN {column}"))
            await conn.execute(text("INSERT INTO github_workspaces "
                "(scope_id, path, kind, dispatchable, enabled, lease_token, lease_release_reminded_at, created_at, updated_at) "
                "VALUES (1, '/private/lease', 'worktree', 1, 1, 'synthetic-lease', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            before = (await conn.execute(text("SELECT * FROM github_workspaces"))).mappings().one()
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            after = (await conn.execute(text("SELECT * FROM github_workspaces"))).mappings().one()
            assert all(after[key] == value for key, value in before.items())
            assert after["lease_release_reminder_count"] == 0
            assert after["lease_release_reminder_started_at"] is None
            await conn.execute(text("UPDATE github_workspaces SET lease_release_reminder_count=4"))
            await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(text("SELECT lease_release_reminder_count FROM github_workspaces")) == 4
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_required_check_tables_are_additive_and_restart_preserves_records():
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("INSERT INTO agent_team_presets (id,name,description,created_at,updated_at,autonomy_enabled) "
                "VALUES (1,'Existing','Keep original facts',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,1)"))
            await conn.execute(text("INSERT INTO github_team_progress (preset_id,fingerprint,last_progress_at,items) "
                "VALUES (1,'semantic',CURRENT_TIMESTAMP,'{}')"))
            for _ in range(2):
                await conn.run_sync(Base.metadata.create_all)
                await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(text('SELECT description FROM agent_team_presets WHERE id=1'))=='Keep original facts'
            assert await conn.scalar(text('SELECT fingerprint FROM github_team_progress WHERE preset_id=1'))=='semantic'
            for table in ('github_required_check_watches','github_required_check_recipients','github_team_progress'):
                assert await _sqlite_columns(conn,table)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dispatch_priority_migration_is_additive_and_repeats_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if "dispatch_priority" in await _sqlite_columns(conn, "github_work_items"):
                await conn.execute(text("ALTER TABLE github_work_items DROP COLUMN dispatch_priority"))
            await conn.execute(text(
                "INSERT INTO github_work_items (id, scope_id, issue_number, issue_title, issue_url, github_updated_at, "
                "dispatch_status, issue_type, retry_count, approval_round_count, active_scope_revision, "
                "attempt_phase, diagnostic_retry_count, created_at, updated_at) VALUES "
                "(1, 1, 5, 'Existing', 'url', CURRENT_TIMESTAMP, 'verifying', 'code', 7, 2, 1, "
                "'diagnostic', 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            before = dict((await conn.execute(text("SELECT * FROM github_work_items"))).mappings().one())
            await _run_sqlite_compat_migrations(conn)
            assert "dispatch_priority" in await _sqlite_columns(conn, "github_work_items")
            after = (await conn.execute(text("SELECT * FROM github_work_items"))).mappings().one()
            assert all(after[key] == value for key, value in before.items())
            assert after["dispatch_priority"] is None
            await conn.execute(text("UPDATE github_work_items SET dispatch_priority=3 WHERE id=1"))
            await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(text("SELECT dispatch_priority FROM github_work_items WHERE id=1")) == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_supervisor_binding_version_column_migrates_existing_teams_and_repeats_safely():
    """#1298: an older table gets the version column, existing teams start at 0, and a repeat changes nothing."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN supervisor_binding_version"))
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN supervisor_last_run_id"))
            await conn.execute(text("ALTER TABLE agent_team_presets DROP COLUMN supervisor_checkin_via"))
            await conn.execute(text("INSERT INTO agent_team_presets (name, description, created_at, updated_at, autonomy_enabled) "
                                    "VALUES ('Existing', 'Keep this team.', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
                columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
                assert "supervisor_binding_version" in columns
                row = (await conn.execute(text(
                    "SELECT description, supervisor_binding_version, supervisor_last_run_id, "
                    "supervisor_checkin_via FROM agent_team_presets"
                ))).one()
                assert tuple(row) == ("Keep this team.", 0, None, "token")
            info = {row[1]: row for row in (await conn.execute(text("PRAGMA table_info(agent_team_presets)"))).all()}
            assert info["supervisor_binding_version"][3] == 1 and info["supervisor_binding_version"][4] == "0"  # NOT NULL, DEFAULT 0
            await conn.execute(text("UPDATE agent_team_presets SET supervisor_binding_version = 4"))
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("SELECT supervisor_binding_version FROM agent_team_presets"))).scalar_one() == 4
    finally:
        await engine.dispose()


# #1298: every team has an active context key, which names its lifetime. The startup step is one statement.
async def _team_keys(conn):
    return [tuple(row) for row in (await conn.execute(text(
        "SELECT numeric_id, context_key, retired_at IS NULL FROM factory_context_keys WHERE key_kind = 'team' ORDER BY id"))).all()]


async def _insert_teams(conn, *names):
    for name in names:
        await conn.execute(text("INSERT INTO agent_team_presets (name, created_at, updated_at, autonomy_enabled) "
                                f"VALUES ('{name}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"))
    await conn.commit()


@pytest.mark.asyncio
async def test_existing_teams_get_one_active_key_each_and_the_step_repeats_safely():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _insert_teams(conn, "One", "Two", "Three")
            await conn.execute(text("INSERT INTO factory_context_keys (key_kind, numeric_id, context_key, created_at) "
                                    "VALUES ('team', 2, 'team:2:kept', CURRENT_TIMESTAMP)"))  # team 2 already has an active key
            await conn.execute(text("INSERT INTO factory_context_keys (key_kind, numeric_id, context_key, created_at, retired_at) "
                                    "VALUES ('team', 3, 'team:3:old', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))  # a retired key of team 3
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            keys = await _team_keys(conn)
            active = {team_id: key for team_id, key, is_active in keys if is_active}
            assert sorted(active) == [1, 2, 3] and len(set(active.values())) == 3
            assert active[2] == "team:2:kept"
            assert ("team:3:old" in [key for _, key, _ in keys]) and (3, "team:3:old", 0) in keys
            assert active[1].startswith("team:1:") and active[3].startswith("team:3:") and active[3] != "team:3:old"
            await _run_sqlite_compat_migrations(conn)
            assert await _team_keys(conn) == keys
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_fault_after_the_key_step_leaves_no_key_rows_and_a_rerun_succeeds(monkeypatch):
    import app.services.factory_audit_service as audit
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _insert_teams(conn, "One", "Two")
            real = audit.install_forward_coverage

            async def broken(connection):
                raise RuntimeError("fault after the key step")

            monkeypatch.setattr(audit, "install_forward_coverage", broken)
            with pytest.raises(RuntimeError):
                await _run_sqlite_compat_migrations(conn)
            await conn.rollback()
            assert await _team_keys(conn) == []
            monkeypatch.setattr(audit, "install_forward_coverage", real)
            await _run_sqlite_compat_migrations(conn)
            assert sorted(team_id for team_id, _, is_active in await _team_keys(conn) if is_active) == [1, 2]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_normal_startup_order_keeps_every_team_and_gives_each_a_key(tmp_path):
    """The order init_db uses: create_all in one transaction, then the compat step on its own connection."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for name in ("Old one", "Old two"):
                await conn.execute(text("INSERT INTO agent_team_presets (name, created_at, updated_at, autonomy_enabled) "
                                        f"VALUES ('{name}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"))
        async with engine.begin() as conn:  # a second startup of the same file
            await conn.run_sync(Base.metadata.create_all)
        async with engine.connect() as conn:
            await _run_sqlite_compat_migrations(conn)
        async with engine.connect() as conn:
            names = [row[0] for row in (await conn.execute(text("SELECT name FROM agent_team_presets ORDER BY id"))).all()]
            assert names == ["Old one", "Old two"]
            assert sorted(team_id for team_id, _, is_active in await _team_keys(conn) if is_active) == [1, 2]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledgements_table_from_the_compat_pass_alone():
    # #2073 (IH-4b): a database from before acknowledgements existed gets the table, its index and its foreign keys
    # from the compatibility pass itself, without another create_all; a second pass changes nothing.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE installation_acknowledgements"))
            await _run_sqlite_compat_migrations(conn)
            ddl = await conn.scalar(text(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='installation_acknowledgements'"))
            assert ddl is not None
            keys = {(row["table"], row["on_delete"]) for row in (await conn.execute(
                text("PRAGMA foreign_key_list(installation_acknowledgements)"))).mappings().all()}
            assert keys == {("team_github_scopes", "CASCADE"), ("factory_users", "SET NULL")}
            indexes = {row["name"] for row in (await conn.execute(
                text("PRAGMA index_list(installation_acknowledgements)"))).mappings().all()}
            assert "ix_installation_acknowledgements_scope_code" in indexes
            await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(text(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='installation_acknowledgements'")) == ddl
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_users_and_directors_schema_on_a_pre_step_one_database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.execute(text("""CREATE TABLE agent_team_presets (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_by TEXT,
                created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
            )"""))
            await conn.execute(text("""INSERT INTO agent_team_presets
                VALUES (1, 'Legacy fixture', 'fixture-client', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""))
            # Startup creates missing tables, then upgrades the existing team table.
            await conn.run_sync(Base.metadata.create_all)
            assert "created_by_user_id" not in await _sqlite_columns(conn, "agent_team_presets")
            await _run_sqlite_compat_migrations(conn)

            tables = set((await conn.scalars(text("SELECT name FROM sqlite_master WHERE type='table'"))).all())
            assert {"factory_users", "team_directors"} <= tables
            assert "created_by_user_id" in await _sqlite_columns(conn, "agent_team_presets")
            assert (await conn.execute(text("SELECT created_by, created_by_user_id FROM agent_team_presets"))).one() == (
                "fixture-client", None,
            )
            indexes = (await conn.execute(text("PRAGMA index_list(factory_users)"))).mappings().all()
            assert any(row["name"] == "uix_factory_users_bootstrap" and row["unique"] and row["partial"]
                       for row in indexes)
            creator_keys = (await conn.execute(text("PRAGMA foreign_key_list(agent_team_presets)"))).mappings().all()
            assert any(row["from"] == "created_by_user_id" and row["table"] == "factory_users"
                       and row["on_delete"] == "SET NULL" for row in creator_keys)
            await conn.execute(text("""INSERT INTO factory_users
                (id, display_name, role, is_bootstrap, created_at)
                VALUES (100, 'Creator fixture', 'member', 0, CURRENT_TIMESTAMP)"""))
            await conn.execute(text("UPDATE agent_team_presets SET created_by_user_id = 100 WHERE id = 1"))
            await conn.execute(text("DELETE FROM factory_users WHERE id = 100"))
            assert await conn.scalar(text("SELECT created_by_user_id FROM agent_team_presets WHERE id = 1")) is None
            with pytest.raises(IntegrityError):
                await conn.execute(text("""INSERT INTO factory_users
                    (display_name, role, is_bootstrap, created_at)
                    VALUES ('Invalid fixture', 'owner', 0, CURRENT_TIMESTAMP)"""))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_supervisor_owner_column_is_nullable_indexed_and_preserves_old_rows():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.exec_driver_sql(
                "CREATE TABLE mail_external_actors (id INTEGER PRIMARY KEY, actor_key VARCHAR, "
                "display_name VARCHAR, kind VARCHAR, token_hash VARCHAR, created_at DATETIME)"
            )
            await conn.run_sync(Base.metadata.create_all)
            await conn.exec_driver_sql(
                "INSERT INTO mail_external_actors (actor_key, display_name, kind, token_hash, created_at) "
                "VALUES ('legacy', 'Legacy', 'external_tool', 'synthetic-digest', CURRENT_TIMESTAMP)"
            )
            await _run_sqlite_compat_migrations(conn)
            assert (await conn.exec_driver_sql("SELECT owner_user_id FROM mail_external_actors")).one() == (None,)
            indexes = (await conn.exec_driver_sql("PRAGMA index_list(mail_external_actors)")).all()
            assert any(row[1] == "ix_mail_external_actors_owner_user_id" for row in indexes)
            foreign_keys = (await conn.exec_driver_sql("PRAGMA foreign_key_list(mail_external_actors)")).all()
            assert any(row[2:5] == ("factory_users", "owner_user_id", "id") and row[6] == "SET NULL"
                       for row in foreign_keys)
    finally:
        await engine.dispose()


async def seed_supervisor_owner_upgrade(conn, one_user):
    from app.models.database import TeamDirector

    await conn.run_sync(Base.metadata.create_all)
    await conn.execute(FactoryUser.__table__.insert(), [
        {"id": 1, "display_name": "Sole Director", "role": "admin", "is_bootstrap": True,
         "removed_at": None},
        {"id": 2, "display_name": "Other Director", "role": "member", "is_bootstrap": False,
         "removed_at": datetime(2026, 12, 12) if one_user else None},
    ])
    actor_rows = [
        (1, "shared", False, None, None), (2, "ambiguous", False, None, None),
        (3, "historical", True, None, None), (4, "browser", True, 1, 0),
        (5, "unused", False, None, None), (6, "uncovered-team", False, None, None),
        (7, "partly-uncovered", False, None, None),
    ]
    await conn.execute(MailExternalActor.__table__.insert(), [
        {"id": actor_id, "actor_key": key, "display_name": key, "token_hash": "synthetic-digest",
         "was_bound_as_supervisor": historical, "browser_user_id": browser_user, "browser_admission": admission}
        for actor_id, key, historical, browser_user, admission in actor_rows
    ])
    await conn.execute(AgentTeamPreset.__table__.insert(), [
        {"id": team_id, "name": f"Fixture team {team_id}", "supervisor_actor_id": actor_id}
        for team_id, actor_id in enumerate((1, 1, 2, 2, 6, 7, 7), 1)
    ])
    await conn.execute(TeamDirector.__table__.insert(), [
        {"preset_id": team_id, "user_id": user_id}
        for team_id, user_id in ((1, 1), (2, 1), (3, 1), (4, 2), (6, 1))
    ])
    await conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("one_user", [True, False])
async def test_upgrade_assigns_only_unambiguous_supervisor_owners_and_runs_once(one_user):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await seed_supervisor_owner_upgrade(conn, one_user)
            await _run_sqlite_compat_migrations(conn)
            owners = (await conn.execute(select(MailExternalActor.owner_user_id).order_by(MailExternalActor.id))).scalars().all()
            expected = [1, 1, 1, None, None, 1, 1] if one_user else [1, None, None, None, None, None, None]
            assert owners == expected

            await conn.execute(MailExternalActor.__table__.update().where(MailExternalActor.id == 1)
                               .values(owner_user_id=None))
            await conn.commit()
            await _run_sqlite_compat_migrations(conn)
            assert await conn.scalar(select(MailExternalActor.owner_user_id).where(MailExternalActor.id == 1)) is None
            assert await conn.scalar(text("SELECT count(*) FROM deck_compat_migrations "
                                          "WHERE name = 'v46_supervisor_owner_assignment'")) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="A bound team without a Director prevents ownership assignment.")
async def test_upgrade_every_team_has_a_director_guard_removal(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy import Select

    from app.services.supervisor_ownership import assign_owners_on_upgrade

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await seed_supervisor_owner_upgrade(conn, one_user=False)
            captured = []
            original_having = Select.having

            def without_every_team_predicate(statement, same_director, _every_team_has_director):
                candidate = original_having(statement, same_director)
                captured.append(candidate)
                return candidate

            monkeypatch.setattr(Select, "having", without_every_team_predicate)
            # Run the real candidate read against the fixtures. Substitute every write in the migration.
            result = SimpleNamespace(first=lambda: ("v46_supervisor_owner_assignment",), rowcount=0)
            inert_conn = SimpleNamespace(dialect=conn.dialect, scalars=conn.scalars, execute=AsyncMock(return_value=result))
            await assign_owners_on_upgrade(inert_conn)
            if len(captured) != 1:
                pytest.fail("The fixture did not reach the migration eligibility query.")
            eligible = (await conn.execute(captured[0])).scalars().all()
            if 1 not in eligible:
                pytest.fail("The fixture did not retain the eligible Supervisor.")
            assert 7 not in eligible
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_supervisor_writer_reservations_arrive_with_their_live_writer_index():
    """#2374: a database from before S5a-2 gains the reservation table and its one-live-writer index at startup."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE supervisor_writer_reservations"))
            for _ in range(2):  # startup: create missing tables, then the compat migrations; twice is a no-op
                await conn.run_sync(Base.metadata.create_all)
                await _run_sqlite_compat_migrations(conn)
            ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE name='uix_supervisor_writer_live'"))
            assert "UNIQUE" in ddl and "WHERE released_at IS NULL" in ddl
            row = ("INSERT INTO supervisor_writer_reservations (supervisor_session_id, holder_kind, holder_ref, "
                   "acquired_at, heartbeat_at, released_at) VALUES (7, 'terminal', :ref, CURRENT_TIMESTAMP, "
                   "CURRENT_TIMESTAMP, :released)")
            await conn.execute(text(row), {"ref": "old", "released": datetime(2026, 12, 16)})
            await conn.execute(text(row), {"ref": "live", "released": None})
            with pytest.raises(IntegrityError):
                await conn.execute(text(row), {"ref": "second-live", "released": None})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_maintainer_table_reaches_an_older_database_with_one_active_row():
    """#3228: a database from v4.7 gets the table at startup, and its index alone refuses a second active maintainer."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE factory_maintainers"))
            for _ in range(2):
                await conn.run_sync(Base.metadata.create_all)
                await _run_sqlite_compat_migrations(conn)
            row = ("INSERT INTO factory_maintainers (display_name, token_sha256, created_at, token_issued_at, "
                   "expires_at, ended_at) VALUES ('Fixture', :digest, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
                   "CURRENT_TIMESTAMP, :ended)")
            for digest in ("first", "second"):
                await conn.execute(text(row), {"digest": digest, "ended": datetime(2026, 12, 31)})
            await conn.execute(text(row), {"digest": "active", "ended": None})
            with pytest.raises(IntegrityError):
                await conn.execute(text(row), {"digest": "second-active", "ended": None})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_conversation_tables_and_chat_revision_reach_an_older_database():
    """#2739: a database from before v4.7 gets the five tables, and a session that was there has no chat."""
    tables = [f"conversation_{name}" for name in ("confirmations", "parts", "messages", "link_codes", "links")]
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for table in tables:
                await conn.execute(text(f"DROP TABLE {table}"))
            await conn.execute(text("ALTER TABLE supervisor_sessions DROP COLUMN chat_revision"))
            await conn.execute(text(
                "INSERT INTO supervisor_sessions (id, actor_id, owner_user_id, preset_id, scope_id, provider, state, "
                "launch_mode, created_at) VALUES (4, 1, 1, 1, 1, 'codex_cli', 'running', 'plain', CURRENT_TIMESTAMP)"
            ))
            for _ in range(2):  # startup: create missing tables, then the compat migrations; twice is a no-op
                await conn.run_sync(Base.metadata.create_all)
                await _run_sqlite_compat_migrations(conn)
            present = set((await conn.scalars(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).all())
            assert set(tables) <= present
            assert (await conn.execute(text("SELECT id, chat_revision FROM supervisor_sessions"))).all() == [(4, None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["permission_mode", "stopped_by_admin_id"])
async def test_supervisor_sessions_from_an_older_database_get_the_column(column):
    """#2726, #3564: it is added, a session that was there has no value, and a second start changes nothing."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Not DROP COLUMN: SQLite refuses it for a column with a foreign key.
            ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE name = 'supervisor_sessions'"))
            older = re.sub(rf"\n\s*({column} |FOREIGN KEY\({column}\))[^\n]*", "", ddl)
            await conn.execute(text("DROP TABLE supervisor_sessions"))
            await conn.execute(text(re.sub(r",\s*\)$", "\n)", older)))
            assert column not in {row[1] for row in await conn.execute(text("PRAGMA table_info(supervisor_sessions)"))}
            await conn.execute(text(
                "INSERT INTO supervisor_sessions (id, actor_id, owner_user_id, preset_id, scope_id, provider, state, "
                "launch_mode, created_at) VALUES (4, 1, 1, 1, 1, 'codex_cli', 'running', 'plain', CURRENT_TIMESTAMP)"
            ))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text(f"SELECT id, {column} FROM supervisor_sessions"))).all() == [(4, None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_chat_messages_from_an_older_database_are_in_no_thread():
    """#3392: the column is added, a message that was there keeps its text, and a second start changes nothing."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE conversation_messages DROP COLUMN thread_id"))
            await conn.execute(text(
                "INSERT INTO conversation_messages (id, format_version, link_id, actor_id, conversation_id, seq, "
                "direction, speaker, kind, content_kind, entry_method, channel, account_key, chat_key, reference, body, "
                "created_at, state, state_changed_at, notified_reasons, waiting_notices, forwarded, edited) "
                "VALUES (4, 1, 1, 1, 'c', 1, 'in', 'owner', 'text', 'text', 'typed', 'slack', 'T1:A1', 'D1', 'K7M2QX', "
                "'yes', CURRENT_TIMESTAMP, 'waiting', CURRENT_TIMESTAMP, '[]', 0, 0, 0)"
            ))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            rows = (await conn.execute(text("SELECT id, body, thread_id FROM conversation_messages"))).all()
            assert rows == [(4, "yes", None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_wake_attempts_from_an_older_database_get_the_resubmit_time():
    """#2725: the column is added, a row that was there keeps no time, and a second start changes nothing."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE mail_wake_attempts DROP COLUMN resubmitted_at"))
            await conn.execute(text(
                "INSERT INTO mail_wake_attempts (id, member_id, actor_type, source, reason_code, correlation_id, "
                "unread_count, pending_count, result, created_at) "
                "VALUES (7, 1, 'server', 'auto_nudge', 'auto_nudge', 'c', 1, 0, 'delivered', CURRENT_TIMESTAMP)"
            ))
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            assert (await conn.execute(text("SELECT id, resubmitted_at FROM mail_wake_attempts"))).all() == [(7, None)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_supervisor_control_is_added_off_and_an_older_controller_can_still_write():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    inserts = {
        "user_sessions": "INSERT INTO user_sessions (user_id, token_sha256, client, created_at, last_used_at, expires_at) "
                         "VALUES (1, :key, 'mobile', '2026-12-26', '2026-12-26', '2027-01-26')",
        "signin_attempts": "INSERT INTO signin_attempts (handle_sha256, flow, created_at, expires_at) "
                           "VALUES (:key, 'mobile', '2026-12-26', '2026-12-27')",
    }
    try:
        async with engine.connect() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for table, insert in inserts.items():
                await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN supervisor_control"))
                await conn.execute(text(insert), {"key": "before"})
            await conn.commit()
            for _ in range(2):
                await _run_sqlite_compat_migrations(conn)
            for table, insert in inserts.items():
                await conn.execute(text(insert), {"key": "after"})  # v4.6 names only the columns it knows
                assert (await conn.execute(text(f"SELECT supervisor_control FROM {table}"))).scalars().all() == [0, 0]
    finally:
        await engine.dispose()
