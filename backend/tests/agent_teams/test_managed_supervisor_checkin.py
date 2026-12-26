"""A managed report reuses an external identity without inheriting its Mail authority."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.database import (
    AgentTeamPreset, FactoryContextKey, MailAgentSession, MailExternalActor,
    ManagedSupervisorRun, SupervisorReportGrant,
)
from app.services.supervisor_runner import store
from tests.agent_teams.conftest import direct
from tests.agent_teams.test_agent_team_supervisor import (
    _supervisor_client, keyed_team, make_actor, make_team, put_supervisor,
    read_supervisor, supervisor_member,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
MAIL = "/api/v1/external/agent-mail"
ACTOR_TOKEN = "synthetic-actor-token"  # credential of keyed_team's external actor


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def verifier(token):
    return sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Run:
    team: int
    actor: int
    id: str
    token: str


@pytest_asyncio.fixture
async def client(db, monkeypatch):
    async with _supervisor_client(db, monkeypatch) as api:
        yield api


async def reserve_bound(db, client, team_id, actor_id):
    binding = await put_supervisor(client, team_id, {"actor_id": actor_id})
    assert binding.status_code == 200
    observation = binding.json()
    spec = {"bindings": {str(team_id): {"key": observation["team_context_key"],
                                       "version": observation["binding_version"]}},
            "checkout": "/disposable/project", "harness": "claude", "model": None, "effort": None}
    reservation = await store.reserve(db, uuid4(), actor_id, spec)
    assert reservation.report_token
    reservation.run.state = "running"
    await db.commit()
    return Run(team_id, actor_id, reservation.run.run_id, reservation.report_token)


@pytest_asyncio.fixture
async def run(db, client):
    team, actor = await keyed_team(db)
    return await reserve_bound(db, client, team.id, actor.id)


async def checkin(client, team_id, token=None, run_id=None, note="Checked."):
    payload = {"preset_id": team_id, "note": note,
               "next_check_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}
    if run_id is not None:
        payload["run_id"] = run_id
    return await client.post(f"{MAIL}/supervisor-checkin", json=payload, headers=bearer(token) if token else {})


async def test_reconnect_reports_as_the_same_actor_without_registering_or_rotating(db, client, run, monkeypatch):
    team = await db.get(AgentTeamPreset, run.team)
    _, session = await supervisor_member(db, team)
    original_session = (session.id, session.session_key, session.capability_token_hash)
    first = await checkin(client, run.team, run.token, run.id, "Before reconnect.")
    assert first.status_code == 200
    assert first.json()["address"]["actor_id"] == run.actor
    assert first.json()["run_id"] == run.id

    # No controller-side object or credential is carried across to the fresh request session.
    async with async_sessionmaker(db.bind, expire_on_commit=False)() as fresh_db:
        async with _supervisor_client(fresh_db, monkeypatch) as fresh_client:
            await direct(fresh_db, run.team)
            before = await read_supervisor(fresh_client, run.team)
            assert (before["note"], before["run_id"]) == ("Before reconnect.", run.id)
            second = await checkin(fresh_client, run.team, run.token, run.id, "After reconnect.")
            assert second.status_code == 200
            after = await read_supervisor(fresh_client, run.team)
            assert (after["note"], after["actor_id"], after["run_id"]) == ("After reconnect.", run.actor, run.id)
            for private in (run.token, verifier(run.token), ACTOR_TOKEN, verifier(ACTOR_TOKEN)):
                assert private not in first.text and private not in second.text and private not in str(after)
        actors = (await fresh_db.execute(select(MailExternalActor.id, MailExternalActor.token_hash))).all()
        assert actors == [(run.actor, verifier(ACTOR_TOKEN))]
        sessions = (await fresh_db.execute(select(MailAgentSession.id, MailAgentSession.session_key,
                                                  MailAgentSession.capability_token_hash))).all()
        assert sessions == [original_session]


async def test_legacy_report_and_new_binding_do_not_reuse_managed_correlation(client, run):
    managed = await checkin(client, run.team, run.token, run.id)
    assert managed.status_code == 200 and managed.json()["run_id"] == run.id
    legacy = await checkin(client, run.team, ACTOR_TOKEN, note="External process.")
    assert legacy.status_code == 200 and legacy.json().get("run_id") is None
    observation = await read_supervisor(client, run.team)
    assert (observation["note"], observation.get("run_id")) == ("External process.", None)

    assert (await checkin(client, run.team, run.token, run.id)).status_code == 200
    # Even a new binding to the same actor is a different reviewed version.
    rebound = await put_supervisor(client, run.team, {"actor_id": run.actor, "grace_seconds": 90})
    assert rebound.status_code == 200 and rebound.json().get("run_id") is None
    assert (await checkin(client, run.team, run.token, run.id)).status_code == 403
    assert (await read_supervisor(client, run.team)).get("run_id") is None


async def test_only_the_scoped_bearer_with_its_own_run_can_report(db, client, run):
    other = await reserve_bound(db, client, await make_team(client, "Other"),
                                await make_actor(db, "synthetic-other-actor", owned=True))
    assert (await checkin(client, other.team, other.token, other.id)).status_code == 200
    assert (await checkin(client, run.team, run_id=run.id)).status_code == 401
    for token, run_id in [(ACTOR_TOKEN, run.id), (run.id, run.id), (other.token, run.id),
                          (run.token, other.id), (other.token, other.id)]:
        assert (await checkin(client, run.team, token, run_id)).status_code == 403
    assert (await read_supervisor(client, run.team))["checked_at"] is None

    # A team newly bound to the same actor isn't covered by its existing run's reviewed team set.
    extra_team = await make_team(client, "New team for the actor")
    assert (await put_supervisor(client, extra_team, {"actor_id": run.actor})).status_code == 200
    assert (await checkin(client, extra_team, run.token, run.id)).status_code == 403
    assert (await read_supervisor(client, extra_team))["checked_at"] is None

    # The report-only grant cannot be presented as an ordinary Mail credential on any of these paths.
    assert (await checkin(client, run.team, run.token)).status_code == 401
    assert (await client.get(f"{MAIL}/actors/me", headers=bearer(run.token))).status_code == 401
    refused = await client.put(f"{MAIL}/work-items/1/difficulty", json={"difficulty": "medium"},
                               headers=bearer(run.token))
    assert refused.status_code == 401


@pytest.mark.parametrize("change", ["key", "version", "actor", "rotated", "revoked", "grant", "not_running", "ended"])
async def test_change_after_authentication_fences_the_final_report_write(db, client, run, monkeypatch, change):
    # Start healthy: no status transition writes are necessary before accepting the next promise.
    assert (await checkin(client, run.team, ACTOR_TOKEN, note="Prior report.")).status_code == 200
    before = await read_supervisor(client, run.team)
    at = datetime.now(timezone.utc).replace(tzinfo=None)
    team = update(AgentTeamPreset).where(AgentTeamPreset.id == run.team)
    actor = update(MailExternalActor).where(MailExternalActor.id == run.actor)
    lifecycle = update(ManagedSupervisorRun).where(ManagedSupervisorRun.run_id == run.id)
    change_statement = {
        "key": update(FactoryContextKey).where(FactoryContextKey.context_key == before["team_context_key"])
        .values(context_key=f"team:{run.team}:replacement"),
        "version": team.values(supervisor_binding_version=before["binding_version"] + 1),
        "actor": team.values(supervisor_actor_id=None),
        "rotated": actor.values(token_hash=verifier("replacement-external-credential")),
        "revoked": actor.values(revoked_at=at),
        "grant": delete(SupervisorReportGrant).where(SupervisorReportGrant.run_id == run.id),
        "not_running": lifecycle.values(state="ownership_unknown"),
        "ended": lifecycle.values(ended_at=at),
    }[change]
    execute = db.execute
    fired = False

    async def before_write(statement, *args, **kwargs):
        nonlocal fired
        if not fired and getattr(statement, "is_update", False) and statement.table.name == AgentTeamPreset.__tablename__:
            fired = True
            changed = await execute(change_statement.execution_options(synchronize_session=False))
            assert changed.rowcount == 1
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", before_write)
    refused = await checkin(client, run.team, run.token, run.id, "Stale report.")
    assert fired and refused.status_code == 403
    after = await read_supervisor(client, run.team)
    assert (after["note"], after["checked_at"], after["next_check_at"], after.get("run_id")) == (
        "Prior report.", before["checked_at"], before["next_check_at"], None)


async def test_managed_shim_uses_only_the_private_file_and_never_registers(tmp_path, monkeypatch):
    from mcp_shim import agent_mail_server as shim

    run_id = str(uuid4())
    monkeypatch.setattr(shim, "_MANAGED_RUN", run_id)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    # An ambient privileged credential must not be used, even if the private file disappears.
    monkeypatch.setenv("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN", ACTOR_TOKEN)
    monkeypatch.setattr(shim, "_guard", lambda: pytest.fail("member registration attempted"))
    calls = []

    def transport(method, url, *, headers, json, **kwargs):
        calls.append((method, url, headers, json))
        return httpx.Response(200, json={"run_id": run_id}, request=httpx.Request(method, url))

    monkeypatch.setattr(shim.httpx, "request", transport)
    promise = "2030-01-01T01:00:00Z"
    refused = shim.synth_city_supervisor_checkin(7, promise)
    assert not refused["ok"] and not calls
    secret = tmp_path / "report"
    secret.touch(mode=0o600)
    secret.write_text("disposable-report-only-grant\n", encoding="ascii")
    result = shim.synth_city_supervisor_checkin(7, promise, "Read-only report.")
    assert result == {"ok": True, "data": {"run_id": run_id}}
    assert calls == [("POST", f"{shim.DECK_API}/external/agent-mail/supervisor-checkin",
                      bearer("disposable-report-only-grant"), {"preset_id": 7, "next_check_at": promise,
                      "note": "Read-only report.", "run_id": run_id})]
    # Managed MCP dispatch cannot perform a normal actor mutation or trigger member registration.
    denied = await shim.mcp.call_tool("synth_city_send_message", {"to_member_id": 1, "body": "Not authorized."})
    assert not denied["ok"] and len(calls) == 1
