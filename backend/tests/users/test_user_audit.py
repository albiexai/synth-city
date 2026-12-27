"""Audit attribution follows the authorized user and preserves historical actors."""
# ruff: noqa: F811  (`factory` is the shared pytest fixture imported from the local sign-in tests)

from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.config import settings
from app.models.database import AgentTeamPreset, FactoryAuditEvent, FactoryUser
from app.services import factory_audit_service as audit
from app.services.campaign_finish_service import _require_director
from app.services.principal import current_principal, operator_key_source
from app.services.user_sessions import USER_SESSION_HEADER
from tests import auth_clients as callers
from tests.test_auth_clients import session_maker as session_maker
from tests.users.test_local_signin import factory as factory
from tests.users.test_sign_out_everywhere import first_admin, other_admin, sign_in
from tests.users.test_team_directors_api import PRESETS, seed_directed_team
from tests.users.test_users_api import OPERATOR, acting_as, policy_events, seed_user
from tests.users.test_users_api import user_client as user_client, user_store as user_store

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


async def test_operator_key_write_records_the_bootstrap_user(user_client, user_store):
    async with user_store.begin() as db:
        team = AgentTeamPreset(name="Audit fixture")
        db.add(team)
        await db.flush()
    response = await user_client.put(f"{PRESETS}/{team.id}/dispatch-pause", headers=OPERATOR,
                                     json={"paused": True, "reason": "Audit fixture"})
    assert response.status_code == 200
    async with user_store() as db:
        bootstrap = await db.scalar(select(FactoryUser).where(FactoryUser.is_bootstrap.is_(True)))
        [record] = (await db.scalars(select(FactoryAuditEvent))).all()
        assert record.actor_user_id == bootstrap.id
        assert (record.actor_kind, record.actor_reference, record.via) == (
            "operator", "shared-operator-credential", "api",
        )
        _require_director({"actor_kind": record.actor_kind, "actor_user_id": record.actor_user_id})
    assert audit.derive_actor(actor_kind="operator").get("actor_user_id") is None


async def test_bootstrap_audit_attribution_survives_request_rollback(user_store, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR["X-Synth-City-Operator-Token"])
    request = Request({"type": "http", "headers": [(key.lower().encode(), value.encode())
                                                   for key, value in OPERATOR.items()]})
    async with user_store() as db:
        principal = await operator_key_source(request, db)
        assert principal is not None
        token = current_principal.set(principal)
        try:
            actor = audit.derive_actor(actor_kind="operator", via="api")
            assert actor["actor_user_id"] == principal.user_id
            await db.rollback()
            replacement = await seed_user(db, "unrelated-user")
            assert replacement.id == principal.user_id
            await audit.record_observation(
                db, event_kind="policy_change", source="rollback-fixture", occurred_at=datetime(2026, 12, 6),
                actor=actor, action_outcome="rejected",
            )
        finally:
            current_principal.reset(token)

    async with user_store() as db:
        [record] = (await db.scalars(select(FactoryAuditEvent))).all()
        bootstrap_id = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))
        assert bootstrap_id is not None and bootstrap_id != principal.user_id
        assert record.actor_user_id == bootstrap_id
        assert (record.action_outcome, record.actor_kind, record.actor_reference, record.via) == (
            "rejected", "operator", "shared-operator-credential", "api",
        )


async def test_director_change_records_acting_and_subject_users(user_client, user_store):
    async with user_store.begin() as db:
        director = await seed_user(db, "director")
        subject = await seed_user(db, "subject")
        team = await seed_directed_team(db, director)
    response = await user_client.post(f"{PRESETS}/{team.id}/directors", headers=acting_as(director.id),
                                      json={"user_id": subject.id})
    assert response.status_code == 201
    async with user_store() as db:
        [record] = await policy_events(db)
        assert record.actor_user_id == director.id
        assert record.team_preset_id == team.id
        assert record.sanitized_reason == f"Added a Director assignment for user {subject.id}."


@asynccontextmanager
async def migrated_legacy_fixture(path):
    from app.database import Base, _run_sqlite_compat_migrations
    from app.main import app  # noqa: F401 - register API models

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.connect() as conn:
            # These two v4.4 tables predate the Step 1 identity columns.
            await conn.execute(text("""CREATE TABLE agent_team_presets (
                id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, description VARCHAR, created_by VARCHAR,
                created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, autonomy_enabled BOOLEAN NOT NULL,
                dispatch_paused BOOLEAN DEFAULT 0 NOT NULL, dispatch_pause_reason VARCHAR, dispatch_paused_by VARCHAR,
                leader_slot_id INTEGER, leader_ack_timeout_seconds INTEGER, leader_ack_max_wait_seconds INTEGER,
                mail_request_unanswered_seconds INTEGER, github_team_idle_timeout_seconds INTEGER,
                github_publish_summaries_enabled BOOLEAN, github_owner_idle_timeout_seconds INTEGER,
                github_nudge_grace_seconds INTEGER, wake_followup_enabled BOOLEAN, wake_followup_delay_seconds INTEGER,
                parent_issue_url VARCHAR, backlog_milestone VARCHAR, planned_decisions JSON,
                supervisor_actor_id INTEGER REFERENCES mail_external_actors(id) ON DELETE SET NULL,
                supervisor_checked_at DATETIME, supervisor_next_check_at DATETIME, supervisor_note VARCHAR,
                supervisor_last_run_id VARCHAR, supervisor_grace_seconds INTEGER,
                supervisor_binding_version INTEGER DEFAULT 0 NOT NULL, supervisor_observed_status VARCHAR
            )"""))
            await conn.execute(text("""CREATE TABLE factory_audit_events (
                id INTEGER PRIMARY KEY, occurred_at DATETIME NOT NULL, recorded_at DATETIME NOT NULL,
                event_kind VARCHAR NOT NULL, source VARCHAR NOT NULL, record_kind VARCHAR NOT NULL,
                fact_source VARCHAR, fact_time DATETIME, actor_kind VARCHAR NOT NULL, actor_member_id INTEGER,
                actor_session_id INTEGER, actor_reference VARCHAR, via VARCHAR,
                team_preset_id INTEGER REFERENCES agent_team_presets(id) ON DELETE SET NULL,
                team_slot_id INTEGER REFERENCES agent_team_slots(id) ON DELETE SET NULL,
                scope_id INTEGER REFERENCES team_github_scopes(id) ON DELETE SET NULL,
                item_id INTEGER REFERENCES github_work_items(id) ON DELETE SET NULL,
                revision_id INTEGER REFERENCES github_attempt_scope_revisions(id) ON DELETE SET NULL,
                request_id INTEGER REFERENCES github_approval_requests(id) ON DELETE SET NULL,
                team_context_key VARCHAR, scope_context_key VARCHAR, item_context_key VARCHAR,
                context_snapshot JSON, correlation_id VARCHAR, operation_id VARCHAR, replay_key VARCHAR UNIQUE,
                sanitized_reason TEXT, before_values JSON, after_values JSON, action_outcome VARCHAR,
                delivery_outcome VARCHAR, completion_kind VARCHAR, human_review_evidence JSON
            )"""))
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("""INSERT INTO factory_audit_events
                (id, occurred_at, recorded_at, event_kind, source, record_kind, actor_kind, actor_reference, via)
                VALUES (1, '2026-12-01 08:00:00', '2026-12-01 08:00:01', 'policy_change', 'legacy-fixture',
                        'observed', 'operator', 'shared-operator-credential', 'ui')
            """))
            await _run_sqlite_compat_migrations(conn)
            await _run_sqlite_compat_migrations(conn)
        yield engine
    finally:
        await engine.dispose()


async def test_audit_upgrade_preserves_legacy_actor_and_fact(tmp_path):
    async with migrated_legacy_fixture(tmp_path / "audit-legacy.db") as engine:
        async with AsyncSession(engine) as db:
            record = await db.get(FactoryAuditEvent, 1)
            assert record.actor_user_id is None
            assert (record.actor_kind, record.actor_reference, record.via) == (
                "operator", "shared-operator-credential", "ui",
            )
            assert record.source == "legacy-fixture"
            assert record.occurred_at == datetime(2026, 12, 1, 8)
            assert record.recorded_at == datetime(2026, 12, 1, 8, 0, 1)
        # A key write on the upgraded tables records its user.
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker.begin() as db:
            db.add(AgentTeamPreset(id=1, name="Upgraded team"))
        with callers.gated_app(maker) as app:
            async with callers.emergency_key(app) as key:
                paused = await key.put(f"{PRESETS}/1/dispatch-pause", json={"paused": True, "reason": "Upgraded"})
        assert paused.status_code == 200
        async with maker() as db:
            bootstrap_id = await db.scalar(select(FactoryUser.id).where(FactoryUser.is_bootstrap.is_(True)))
            written = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.id > 1))).one()
            assert (written.actor_kind, written.actor_user_id, written.via) == ("operator", bootstrap_id, "api")
            assert (await db.get(AgentTeamPreset, 1)).dispatch_paused


async def test_a_local_admins_writes_say_local_signin(factory, monkeypatch):
    """The label is in the event, the audit answer and the removed-users list. With the switch off it is not answered."""
    admin_id, removed_id = await first_admin(factory), await other_admin(factory)
    async with factory.begin() as db:
        subject = await seed_user(db, "subject")
    tokens = {method: (await sign_in(factory, admin_id, method=method))[1] for method in ("local", "github")}
    events = f"{settings.api_v1_prefix}/factory/audit-events"
    with callers.gated_app(factory) as app:
        async with callers._caller(app, base_url="http://localhost:8000") as browser, callers.emergency_key(app) as key:
            for user_id, method in ((removed_id, "local"), (subject.id, "github")):
                gone = await browser.delete(f"{settings.api_v1_prefix}/users/{user_id}",
                                            headers={USER_SESSION_HEADER: tokens[method]})
                assert gone.status_code == 204
            async with factory.begin() as db:
                name = (await db.get_one(FactoryUser, admin_id)).display_name
                stored = (await policy_events(db))[-2:]
                await audit.record_observation(db, event_kind="fixture", source="fixture", occurred_at=datetime.utcnow(),
                                               actor=audit.derive_actor(actor_kind="system"))
            assert [(e.actor_user_id, e.actor_credential, e.actor_reference) for e in stored] == [
                (admin_id, "local_signin", f"user:{admin_id}"), (admin_id, "session", f"user:{admin_id}")]
            history = (await key.get(f"{settings.api_v1_prefix}/users/history")).json()["removed"]
            assert {row["id"]: row["removed_by"] for row in history} == {removed_id: name, subject.id: name}
            answered = (await key.get(events)).json()["items"]
            assert {row["id"]: row.get("actor_credential") for row in answered if row["event_kind"] == "policy_change"} \
                == {stored[0].id: "local_signin", stored[1].id: "session"}
            assert ["actor_credential" in row for row in answered if row["event_kind"] == "fixture"] == [False]
            monkeypatch.setattr(settings, "signin_required", False)
            assert not any("actor_credential" in row for row in (await key.get(events)).json()["items"])
