"""Audit attribution follows the authorized user and preserves historical actors."""

from datetime import datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.config import settings
from app.models.database import AgentTeamPreset, FactoryAuditEvent, FactoryUser
from app.services import factory_audit_service as audit
from app.services.campaign_finish_service import _require_director
from app.services.principal import current_principal, operator_key_source
from tests.users.test_single_user_unchanged import migrated_legacy_fixture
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
