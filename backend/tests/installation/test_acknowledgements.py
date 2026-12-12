"""#2073 (IH-4b-1, plan H3): readiness-warning acknowledgements through the mounted API and an isolated database."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.v1.router import router
from app.cli import doctor
from app.config import settings
from app.database import get_db
from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, FactoryUser, InstallationAcknowledgement, TeamDirector, TeamGithubScope,
)
from app.services import principal
from app.services.installation import acknowledgements, checks, engine, layout, readiness
from tests.users import test_users_api
from tests.users.test_users_api import OPERATOR, refusal, seed_user

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
SCOPES = "/api/v1/agent-teams/github-scopes"
# The isolated users database fixture, shared with the step-1 user tests.
user_store = test_users_api.user_store


def acting(user_id, credential="session"):
    return {"X-Fixture-User": str(user_id), "X-Fixture-Credential": credential}


@pytest_asyncio.fixture
async def client(user_store, monkeypatch):
    async def fixture_user(request, db):
        claimed = request.headers.get("X-Fixture-User")
        user = await db.get(FactoryUser, int(claimed)) if claimed else None
        if user and user.removed_at is None:
            credential = request.headers.get("X-Fixture-Credential", "session")
            return principal.Principal(user.id, user.role, credential, "api")
        return None

    async def isolated_db():
        async with user_store() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    monkeypatch.setattr(settings, "operator_token", OPERATOR["X-Synth-City-Operator-Token"])
    monkeypatch.setattr(principal, "PRINCIPAL_SOURCES", [fixture_user, principal.operator_key_source])
    app = FastAPI()
    app.dependency_overrides[get_db] = isolated_db
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def result(check_id, state, now, evidence=None, subject=None):
    return engine.CheckResult(
        id=check_id, subject=subject, area=check_id.split(".")[0], severity="recommended",
        state=state, summary=f"fixture {check_id}", evidence=evidence or {}, fix=None, checked_at=now,
    )


def cache_with(monkeypatch, *rows):
    now = datetime.now(UTC)
    cache = engine.CheckCache(60, now)
    cache.store([row(now) if callable(row) else row for row in rows], now)
    monkeypatch.setattr(engine, "check_cache", cache)


async def seed_scope(store, director_login="director"):
    async with store.begin() as db:
        director = await seed_user(db, director_login)
        team = AgentTeamPreset(name="Acknowledging team", created_by_user_id=director.id)
        db.add(team)
        await db.flush()
        db.add(TeamDirector(preset_id=team.id, user_id=director.id, added_by_user_id=director.id))
        scope = TeamGithubScope(preset_id=team.id, repo_owner="fixture", repo_name="repo", repo_path="/tmp/fixture-repo")
        db.add(scope)
        await db.flush()
    return director, scope


async def warnings(store, scope_id):
    async with store() as db:
        held = await acknowledgements.load_acknowledgements(db, scope_id)
    return {row["code"]: row for row in readiness.cached_readiness(scope_id, acknowledgements=held)["warnings"]}


def ack_path(scope_id, code):
    return f"{SCOPES}/{scope_id}/readiness-warnings/{code}/acknowledge"


async def test_ack_marks_acknowledged_with_evidence_and_audit(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    evidence = {"backup_id": "5", "created_at": "2026-12-01T00:00:00+00:00"}
    cache_with(monkeypatch, lambda now: result("services.backup_age", "warn", now, evidence))
    response = await client.post(ack_path(scope.id, "services.backup_age"), headers=acting(director.id),
                                 json={"reason": "  Backups run nightly on the host.  "})
    assert response.status_code == 200
    body = response.json()
    assert body["acknowledged"] is True and body["acknowledged_by"] == "director"
    assert body["reason"] == "Backups run nightly on the host."
    async with user_store() as db:
        row = (await db.scalars(select(InstallationAcknowledgement))).one()
        events = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "installation.warning_acknowledged"))).all()
    assert row.evidence == evidence and row.fingerprint == "backup:5"
    assert (row.actor_credential, row.actor_label, row.actor_user_id) == ("session", "director", director.id)
    assert len(events) == 1 and events[0].scope_id == scope.id
    assert events[0].after_values == {"kind": "services.backup_age", "status": "acknowledged"}
    assert events[0].sanitized_reason == "Backups run nightly on the host."
    assert events[0].correlation_id == f"installation_ack:{scope.id}:services.backup_age:backup:5"
    shown = (await warnings(user_store, scope.id))["services.backup_age"]
    assert shown["state"] == "warn"
    assert (shown["acknowledged"], shown["acknowledged_by"], shown["reason"]) == (
        True, "director", "Backups run nightly on the host.")


@pytest.mark.parametrize("payload", [{"reason": ""}, {"reason": "   "}, {"reason": "x" * 501}, {}])
async def test_ack_requires_reason(client, user_store, monkeypatch, payload):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    response = await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id), json=payload)
    assert response.status_code == 422
    async with user_store() as db:
        assert (await db.scalars(select(InstallationAcknowledgement))).all() == []


async def test_ack_by_non_director_403(client, user_store, monkeypatch):
    _director, scope = await seed_scope(user_store)
    async with user_store.begin() as db:
        outsider = await seed_user(db, "outsider")
        admin = await seed_user(db, "admin", "admin")
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    for user in (outsider, admin):
        response = await client.post(ack_path(scope.id, "resources.disk"), headers=acting(user.id),
                                     json={"reason": "Not mine to accept."})
        assert refusal(response) == (403, "not_team_director")


async def test_ack_lapses_when_fingerprint_changes(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("services.backup_age", "warn", now, {"backup_id": "5"}))
    assert (await client.post(ack_path(scope.id, "services.backup_age"), headers=acting(director.id),
                              json={"reason": "Accepted until the next backup."})).status_code == 200
    assert (await warnings(user_store, scope.id))["services.backup_age"]["acknowledged"] is True
    # A new backup is taken: the same warning state, a new backup id.
    cache_with(monkeypatch, lambda now: result("services.backup_age", "warn", now, {"backup_id": "6"}))
    lapsed = (await warnings(user_store, scope.id))["services.backup_age"]
    assert (lapsed["acknowledged"], lapsed["acknowledged_by"], lapsed["acknowledged_at"], lapsed["reason"]) == (
        False, None, None, None)


async def test_an_acknowledgement_never_holds_for_another_scope(client, user_store, monkeypatch):
    # V2 review 1049: the same global warning with the same evidence, acknowledged in one scope only.
    director, scope_a = await seed_scope(user_store)
    async with user_store.begin() as db:
        team = AgentTeamPreset(name="Second team", created_by_user_id=director.id)
        db.add(team)
        await db.flush()
        db.add(TeamDirector(preset_id=team.id, user_id=director.id, added_by_user_id=director.id))
        scope_b = TeamGithubScope(preset_id=team.id, repo_owner="fixture", repo_name="other", repo_path="/tmp/fixture-other")
        db.add(scope_b)
        await db.flush()
    cache_with(monkeypatch, lambda now: result("services.backup_age", "warn", now, {"backup_id": "5"}))
    assert (await client.post(ack_path(scope_a.id, "services.backup_age"), headers=acting(director.id),
                              json={"reason": "Accepted for this repository."})).status_code == 200
    assert (await warnings(user_store, scope_a.id))["services.backup_age"]["acknowledged"] is True
    other = (await warnings(user_store, scope_b.id))["services.backup_age"]
    assert (other["acknowledged"], other["acknowledged_by"], other["acknowledged_at"], other["reason"]) == (
        False, None, None, None)


async def test_the_latest_acknowledgement_wins(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    for reason in ("First reason.", "Second reason."):
        assert (await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id),
                                  json={"reason": reason})).status_code == 200
    assert (await warnings(user_store, scope.id))["resources.disk"]["reason"] == "Second reason."


async def test_ack_lapses_when_the_evidence_changes(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now, {"free_percent": "9"}))
    assert (await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id),
                              json={"reason": "Cleanup is scheduled."})).status_code == 200
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now, {"free_percent": "4"}))
    assert (await warnings(user_store, scope.id))["resources.disk"]["acknowledged"] is False


@pytest.mark.parametrize(("code", "unit"), [("resources.memory", "MiB"), ("resources.disk", "GiB")])
async def test_resource_ack_tracks_state_and_threshold(client, user_store, monkeypatch, code, unit):
    director, scope = await seed_scope(user_store)

    def observe(available, threshold, state="warn"):
        cache_with(monkeypatch, lambda now: result(code, state, now, {
            f"available_{unit}": str(available), f"threshold_{unit}": str(threshold),
        }))

    observe(2, 10)
    assert (await client.post(ack_path(scope.id, code), headers=acting(director.id),
                              json={"reason": "Resource cleanup is scheduled."})).status_code == 200
    observe(4, 10)
    assert (await warnings(user_store, scope.id))[code]["acknowledged"] is True

    observe(4, 12)
    assert (await warnings(user_store, scope.id))[code]["acknowledged"] is False
    observe(4, 10, state="fail")
    assert (await warnings(user_store, scope.id))[code]["acknowledged"] is False


@pytest.mark.parametrize(("code", "unit"), [("resources.memory", "MiB"), ("resources.disk", "GiB")])
@pytest.mark.parametrize("valid", [True, False], ids=["legacy", "inconsistent-fingerprint"])
async def test_resource_ack_recognizes_valid_legacy_fingerprint(client, user_store, monkeypatch, code, unit, valid):
    director, scope = await seed_scope(user_store)

    def observe(available, threshold):
        cache_with(monkeypatch, lambda now: result(code, "warn", now, {
            f"available_{unit}": str(available), f"threshold_{unit}": str(threshold),
        }))

    observe(2, 10)
    with monkeypatch.context() as legacy:
        legacy.setattr(acknowledgements, "current_fingerprint", acknowledgements.default_fingerprint)
        assert (await client.post(ack_path(scope.id, code), headers=acting(director.id),
                                  json={"reason": "Resource cleanup is scheduled."})).status_code == 200
    async with user_store.begin() as db:
        stored = (await db.scalars(select(InstallationAcknowledgement))).one()
        if not valid:
            stored.fingerprint = "warn:" + "0" * 64
        saved_fingerprint, saved_evidence = stored.fingerprint, stored.evidence

    observe(4, 10)
    assert (await warnings(user_store, scope.id))[code]["acknowledged"] is valid
    observe(4, 12)
    assert (await warnings(user_store, scope.id))[code]["acknowledged"] is False
    async with user_store() as db:
        stored = (await db.scalars(select(InstallationAcknowledgement))).one()
        assert (stored.fingerprint, stored.evidence) == (saved_fingerprint, saved_evidence)


async def test_ack_unknown_code_scope_and_key(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch)
    for code in ("scope.ready_label", "not.a.check"):
        response = await client.post(ack_path(scope.id, code), headers=acting(director.id), json={"reason": "No."})
        assert refusal(response) == (422, "readiness_warning_unknown")
    missing = await client.post(ack_path(scope.id + 99, "resources.disk"), headers=OPERATOR, json={"reason": "No."})
    assert missing.status_code == 404
    monkeypatch.setattr(settings, "operator_token", None)
    keyless = await client.post(ack_path(scope.id, "resources.disk"), json={"reason": "No."})
    assert refusal(keyless) == (503, "operator_token_unconfigured")


async def test_absent_check_stays_unknown_and_lapses_when_a_result_arrives(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch)  # no result for the scope's Supervisor binding
    before = readiness.cached_readiness(scope.id)
    assert (await client.post(ack_path(scope.id, "scope.supervisor_bound"), headers=acting(director.id),
                              json={"reason": "Supervisor is bound next week."})).status_code == 200
    async with user_store() as db:
        held = await acknowledgements.load_acknowledgements(db, scope.id)
    after = readiness.cached_readiness(scope.id, acknowledgements=held)
    entry = {row["code"]: row for row in after["warnings"]}["scope.supervisor_bound"]
    assert (entry["state"], entry["summary"], entry["acknowledged"]) == (
        "unknown", "No check result is available", True)
    assert after["would_block"] == before["would_block"]
    assert held["scope.supervisor_bound"].fingerprint == acknowledgements.ABSENT_FINGERPRINT
    cache_with(monkeypatch, lambda now: result("scope.supervisor_bound", "warn", now, subject=f"scope:{scope.id}"))
    arrived = (await warnings(user_store, scope.id))["scope.supervisor_bound"]
    assert (arrived["state"], arrived["acknowledged"]) == ("warn", False)


async def test_unknown_check_is_never_a_known_result(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.memory", "unknown", now, {"threshold_MiB": "10"}))
    assert (await client.post(ack_path(scope.id, "resources.memory"), headers=acting(director.id),
                              json={"reason": "Probe is flaky."})).status_code == 200
    entry = (await warnings(user_store, scope.id))["resources.memory"]
    assert (entry["state"], entry["acknowledged"]) == ("unknown", True)
    now = datetime.now(UTC)
    unknown = acknowledgements.current_fingerprint(result("resources.memory", "unknown", now))
    for state in ("warn", "pass", "fail"):
        assert acknowledgements.current_fingerprint(result("resources.memory", state, now)) != unknown
    cache_with(monkeypatch, lambda now: result("resources.memory", "warn", now))
    assert (await warnings(user_store, scope.id))["resources.memory"]["acknowledged"] is False


async def test_an_unknown_backup_check_never_holds_for_a_known_backup_warning(client, user_store, monkeypatch):
    # The backup check's own fingerprint ignores the state; an unknown result must still never match a known one.
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("services.backup_age", "unknown", now))
    assert (await client.post(ack_path(scope.id, "services.backup_age"), headers=acting(director.id),
                              json={"reason": "History unreadable for now."})).status_code == 200
    cache_with(monkeypatch, lambda now: result("services.backup_age", "warn", now))  # "No backup is recorded"
    assert (await warnings(user_store, scope.id))["services.backup_age"]["acknowledged"] is False


def fake_credential_reason():
    """A reason holding a credential-shaped value built from obviously fake parts; never a real value."""
    marker = "".join(("FAKE", "ack", "marker")) + "0" * 16
    return marker, f"Accepted after rotation; token={marker} was pasted by mistake."


async def doctor_warnings(store, monkeypatch, tmp_path, scope_id, row):
    # The doctor reads acknowledgements through the same loader as activation readiness; bind it to the test store.
    real = acknowledgements.load_acknowledgements

    async def load(_session, wanted):
        async with store() as db:
            return await real(db, wanted)

    async def run(_ctx):
        return [row]

    monkeypatch.setattr(acknowledgements, "load_acknowledgements", load)
    monkeypatch.setattr(layout, "DEDICATED_LAYOUT_PATH", tmp_path / "absent.toml")
    monkeypatch.setattr(checks, "EXPECTED_CHECK_IDS", frozenset())
    definition = SimpleNamespace(
        id="fixture", modes=frozenset({"quick_start", "dedicated"}), area="fixture",
        depends_on_fields=frozenset(), severity=lambda _ctx: "required", run=run,
    )
    report, _status = await doctor._run_doctor([definition], scope=scope_id)
    return {entry["code"]: entry for entry in report["readiness"]["warnings"]}


async def test_a_credential_in_a_reason_is_never_stored_returned_audited_or_shown(
        client, user_store, monkeypatch, tmp_path):
    # V1 review 1057: the reason is validated as typed, then redacted before it is stored, returned or audited.
    director, scope = await seed_scope(user_store)
    marker, typed = fake_credential_reason()
    now = datetime.now(UTC)
    row = result("resources.disk", "warn", now)
    cache_with(monkeypatch, row)
    response = await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id),
                                 json={"reason": typed})
    assert response.status_code == 200
    async with user_store() as db:
        stored = (await db.scalars(select(InstallationAcknowledgement))).one().reason
        audited = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "installation.warning_acknowledged"))).one().sanitized_reason
    shown = (await warnings(user_store, scope.id))["resources.disk"]["reason"]
    doctored = (await doctor_warnings(user_store, monkeypatch, tmp_path, scope.id, row))["resources.disk"]["reason"]
    for text in (stored, response.json()["reason"], audited, shown, doctored):
        assert marker not in text
        assert "[redacted]" in text and text.startswith("Accepted after rotation;")


async def test_a_stored_raw_reason_is_redacted_when_shown(client, user_store, monkeypatch, tmp_path):
    # A row written another way (or before the write path redacted) still never shows the credential.
    _director, scope = await seed_scope(user_store)
    marker, typed = fake_credential_reason()
    now = datetime.now(UTC)
    row = result("resources.disk", "warn", now)
    cache_with(monkeypatch, row)
    async with user_store.begin() as db:
        db.add(InstallationAcknowledgement(
            scope_id=scope.id, code="resources.disk", fingerprint=acknowledgements.current_fingerprint(row),
            reason=typed, evidence={}, actor_kind="operator", actor_credential="session", actor_label="director",
            acknowledged_at=now.replace(tzinfo=None)))
    shown = (await warnings(user_store, scope.id))["resources.disk"]
    doctored = (await doctor_warnings(user_store, monkeypatch, tmp_path, scope.id, row))["resources.disk"]
    for entry in (shown, doctored):
        assert entry["acknowledged"] is True
        assert marker not in entry["reason"] and "[redacted]" in entry["reason"]


async def test_a_deleted_or_removed_actor_is_never_shown_as_the_emergency_key(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    assert (await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id),
                              json={"reason": "Accepted."})).status_code == 200
    async with user_store.begin() as db:
        (await db.get(FactoryUser, director.id)).removed_at = datetime.now(UTC).replace(tzinfo=None)
    assert (await warnings(user_store, scope.id))["resources.disk"]["acknowledged_by"] == "director"
    async with user_store.begin() as db:
        await db.delete(await db.get(TeamDirector, (scope.preset_id, director.id)))
        await db.execute(TeamGithubScope.__table__.update().values(preset_id=scope.preset_id))
        preset = await db.get(AgentTeamPreset, scope.preset_id)
        preset.created_by_user_id = None
        await db.flush()
        await db.delete(await db.get(FactoryUser, director.id))
    async with user_store() as db:
        row = (await db.scalars(select(InstallationAcknowledgement))).one()
    assert row.actor_user_id is None
    shown = (await warnings(user_store, scope.id))["resources.disk"]
    assert shown["acknowledged_by"] == "director"
    assert shown["acknowledged_by"] != acknowledgements.EMERGENCY_KEY_LABEL


async def test_an_emergency_key_acknowledgement_is_shown_as_the_emergency_key(client, user_store, monkeypatch):
    _director, scope = await seed_scope(user_store)
    async with user_store.begin() as db:
        bootstrap = await seed_user(db, "bootstrap-admin", "admin", bootstrap=True)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    response = await client.post(ack_path(scope.id, "resources.disk"), headers=OPERATOR, json={"reason": "Accepted."})
    assert response.status_code == 200
    assert response.json()["acknowledged_by"] == acknowledgements.EMERGENCY_KEY_LABEL
    async with user_store() as db:
        row = (await db.scalars(select(InstallationAcknowledgement))).one()
    # Linked to the bootstrap user, and still shown as the emergency key by its credential.
    assert (row.actor_credential, row.actor_user_id) == ("emergency_key", bootstrap.id)
    shown = (await warnings(user_store, scope.id))["resources.disk"]
    assert shown["acknowledged_by"] == acknowledgements.EMERGENCY_KEY_LABEL


async def test_deleting_a_scope_with_acknowledgements_succeeds(client, user_store, monkeypatch):
    director, scope = await seed_scope(user_store)
    cache_with(monkeypatch, lambda now: result("resources.disk", "warn", now))
    assert (await client.post(ack_path(scope.id, "resources.disk"), headers=acting(director.id),
                              json={"reason": "Accepted."})).status_code == 200
    async with user_store.begin() as db:
        await db.delete(await db.get(TeamGithubScope, scope.id))
    async with user_store() as db:
        assert (await db.scalars(select(InstallationAcknowledgement))).all() == []
