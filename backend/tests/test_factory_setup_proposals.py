"""Owner decisions on in-memory setup proposals, through the real routes."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from app.models.database import (
    AgentTeamPreset,
    MailExternalActor,
    SupervisorSession,
    TeamDirector,
    TeamGithubScope,
    UserSession,
)
from app.services import factory_audit_service as audit
from app.services.factory_setup import proposals, runner
from app.services.factory_setup import supervisor as setup_supervisor
from app.services.factory_setup.preflight import Check, PreflightResult
from app.services.user_sessions import USER_SESSION_HEADER, resolve_session_identity
from sqlalchemy import delete, update

from tests.auth_clients import admin, emergency_key, supervisor
from tests.test_factory_setup_runner import (
    environment,  # noqa: F401
    setup_events,
)
from tests.users.test_user_sessions import signin_config  # noqa: F401
from tests.users.test_users_api import user_store  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("signin_config")]
URL = "/api/v1/factory/setup-proposals"
REQUEST = {"repo_owner": "Example", "repo_name": "Project", "harness": "codex-cli"}


@pytest_asyncio.fixture
async def world(environment, monkeypatch):  # noqa: F811
    clock = SimpleNamespace(now=0.0)
    store = proposals.ProposalStore(clock=lambda: clock.now)
    monkeypatch.setattr(proposals, "proposal_store", store)
    monkeypatch.setattr(proposals, "setup_layout_check", lambda: Check("ready", "setup_quick_start"))
    monkeypatch.setattr(setup_supervisor.service, "_proved_pane", lambda record, probe: True)
    inspect = runner.inspect_setup
    inspections = []

    async def resolve_binding(db, request, *, owner_user_id, provenance_lookup, supervisor_resolver):
        inspections.append(request)
        result = await inspect(db, request, owner_user_id=owner_user_id, provenance_lookup=provenance_lookup,
                               supervisor_resolver=supervisor_resolver)
        facts = result.facts
        resolution = await supervisor_resolver(request=request, owner_user_id=owner_user_id, checkout=facts.checkout,
            base_branch=facts.base_branch, base_commit=facts.base_commit, reused_records=facts.reused_records)
        if resolution.supervisor is None:
            return PreflightResult({"supervisor": resolution.check})
        return PreflightResult(result.checks, facts=facts.model_copy(update={"supervisor": resolution.supervisor}))

    monkeypatch.setattr(runner, "inspect_setup", resolve_binding)
    async with environment.sessions() as db, admin(environment.app, db) as owner:
        resolved = await resolve_session_identity(db, owner.headers[USER_SESSION_HEADER], datetime.now(UTC), touch=False)
        owner_id = resolved.user.id
        actor = MailExternalActor(actor_key="proposal-fixture", display_name="Supervisor",
                                  token_hash="fixture-not-a-credential", owner_user_id=owner_id)
        team = AgentTeamPreset(name="Source team")
        db.add_all([actor, team])
        await db.flush()
        team.supervisor_actor_id, team.supervisor_binding_source = actor.id, "team"
        scope = TeamGithubScope(preset_id=team.id, repo_owner="Other", repo_name="Source", repo_path="/tmp/fixture")
        db.add_all([scope, TeamDirector(preset_id=team.id, user_id=owner_id)])
        await db.flush()
        session = SupervisorSession(actor_id=actor.id, owner_user_id=owner_id, preset_id=team.id, scope_id=scope.id,
                                    provider="codex-cli", state="running", pane_pid=210, pane_proc_start="220", boot_id="fixture-boot")
        db.add(session)
        await audit.context_key_for(db, "team", team.id)
        await db.commit()
        async with supervisor(environment.app, db, session_id=session.id) as pane:
            yield SimpleNamespace(owner=owner, pane=pane, environment=environment, clock=clock,
                source_team_id=team.id, owner_id=owner_id, session_id=session.id, actor_id=actor.id,
                inspections=inspections)


async def submit(world, request=REQUEST):
    response = await world.pane.post(URL, json=request)
    assert response.status_code == 200
    assert set(response.json()) == {"proposal_id", "status"}
    assert response.json()["status"] == "open"
    return response.json()["proposal_id"]


async def preview(world, proposal_id):
    response = await world.owner.post(f"{URL}/{proposal_id}/preview")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["plan"]["supervisor"]["actor_id"] == world.actor_id
    assert result["plan"]["supervisor"]["session_id"] == world.session_id
    assert result["plan"]["supervisor"]["source_team_id"] == world.source_team_id
    return {"plan_hash": result["plan_hash"]}


async def assert_not_accepted(world):
    async with world.environment.sessions() as db:
        assert await setup_events(db) == []


async def test_submit_checks_form_only_and_owner_can_read(world):
    bad = await world.pane.post(URL, json={**REQUEST, "repo_name": "private\nvalue"})
    assert bad.status_code == 422 and bad.json() == {"detail": "setup_request_invalid"}
    assert "private" not in bad.text
    guide = Path(__file__).resolve().parents[2] / "docs/guide/supervisor-guide.md"
    section = guide.read_text(encoding="utf-8").split("## Propose a setup for another repository", 1)[1]
    documented_request = json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])
    proposal_id = await submit(world, documented_request)
    assert not world.inspections
    rows = (await world.owner.get(URL)).json()
    assert [row["proposal_id"] for row in rows] == [proposal_id]
    assert rows[0]["request"] == documented_request
    await assert_not_accepted(world)


async def test_proposal_owner_is_the_only_decider(world):
    proposal_id = await submit(world)
    async with world.environment.sessions() as db, admin(world.environment.app, db) as other, emergency_key(world.environment.app) as emergency:
        for caller, status in ((other, 404), (emergency, 403), (world.pane, 403)):
            for method, suffix, payload in (("GET", "", None), ("POST", "/preview", None),
                    ("POST", "/approve", {"plan_hash": "a" * 64}), ("POST", "/decline", None)):
                response = await caller.request(method, f"{URL}/{proposal_id}{suffix}", json=payload)
                assert response.status_code == status
        assert (await other.get(URL)).json() == []
        assert (await other.post(URL, json=REQUEST)).status_code == 403
        assert (await emergency.post(URL, json=REQUEST)).status_code == 403
    assert not world.inspections
    await assert_not_accepted(world)


async def test_old_hash_requires_another_preview(world):
    proposal_id = await submit(world)
    approval = await preview(world, proposal_id)
    world.environment.controls.commit = "b" * 40
    response = await world.owner.post(f"{URL}/{proposal_id}/approve", json=approval)
    assert response.status_code == 409 and response.json()["detail"] == "setup_plan_changed"
    await assert_not_accepted(world)
    assert (await world.owner.get(f"{URL}/{proposal_id}")).json()["status"] == "open"


@pytest.mark.parametrize("change", ["stopped", "directorship", "under acceptance lock", "expiry under acceptance lock"])
async def test_proposal_live_source_required_at_acceptance(world, monkeypatch, change):
    proposal_id = await submit(world)
    approval = await preview(world, proposal_id)
    if change in ("under acceptance lock", "expiry under acceptance lock"):
        original = runner._check_target
        calls = 0

        async def change_after_preview(db, plan, *args):
            nonlocal calls
            await original(db, plan, *args)
            calls += 1
            if calls == 2:
                if change == "expiry under acceptance lock":
                    world.clock.now += 1800
                else:
                    (await db.get(SupervisorSession, world.session_id)).state = "stopping"
                    await db.flush()
        monkeypatch.setattr(runner, "_check_target", change_after_preview)
    else:
        async with world.environment.sessions.begin() as db:
            if change == "stopped":
                (await db.get(SupervisorSession, world.session_id)).state = "stopping"
            else:
                await db.execute(delete(TeamDirector).where(TeamDirector.preset_id == world.source_team_id))
    response = await world.owner.post(f"{URL}/{proposal_id}/approve", json=approval)
    assert response.status_code in (403, 404, 409)
    await assert_not_accepted(world)


@pytest.mark.parametrize("decisions", [("approve", "approve"), ("approve", "decline"), ("decline", "approve")])
async def test_decisions_have_exactly_one_winner(world, decisions):
    proposal_id = await submit(world)
    approval = await preview(world, proposal_id)
    # Exercise concurrent credentials that each need a session-activity write.
    async with world.environment.sessions.begin() as db:
        await db.execute(update(UserSession).where(UserSession.user_id == world.owner_id).values(
            last_used_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)))
    responses = await asyncio.gather(*(world.owner.post(f"{URL}/{proposal_id}/{action}",
        json=approval if action == "approve" else None) for action in decisions))
    winners = [response for response in responses if response.status_code in (200, 202)]
    assert len(winners) == 1
    assert all(response.status_code in (200, 202, 404, 409) for response in responses)
    async with world.environment.sessions() as db:
        events = await setup_events(db)
        if winners[0].status_code == 202:
            result = (await world.owner.get(f"{URL}/{proposal_id}")).json()
            assert result["setup_id"] == winners[0].json()["setup_id"] and result["status"] == "accepted"
            assert [event.context_snapshot["setup_step"] for event in events] == ["accepted"]
        else:
            assert not events


@pytest.mark.parametrize("change", ["expiry", "replacement", "restart"])
async def test_proposals_end_without_effects(world, monkeypatch, change):
    proposal_id = await submit(world)
    approval = await preview(world, proposal_id)
    if change == "expiry":
        world.clock.now += 1800
        assert (await world.owner.get(URL)).json() == []
    elif change == "replacement":
        assert await submit(world) != proposal_id
    else:
        monkeypatch.setattr(proposals, "proposal_store", proposals.ProposalStore())
    response = await world.owner.post(f"{URL}/{proposal_id}/approve", json=approval)
    assert response.status_code == 404
    assert (await world.owner.get(f"{URL}/{proposal_id}")).status_code == 404
    await assert_not_accepted(world)


async def test_cancelled_approval_keeps_accepted_id(world, monkeypatch):
    proposal_id = await submit(world)
    approval = await preview(world, proposal_id)
    original = runner.setup_runner.start
    accepted, release = asyncio.Event(), asyncio.Event()

    async def delayed_answer(*args, **kwargs):
        result = await original(*args, **kwargs)
        accepted.set()
        await release.wait()
        return result
    monkeypatch.setattr(runner.setup_runner, "start", delayed_answer)
    world.clock.now = 1790
    task = asyncio.create_task(world.owner.post(f"{URL}/{proposal_id}/approve", json=approval))
    await asyncio.wait_for(accepted.wait(), timeout=5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    world.clock.now = 1801
    response = await world.owner.get(f"{URL}/{proposal_id}")
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "accepted" and result["setup_id"]
    assert (await world.owner.get(f"/api/v1/factory/setups/{result['setup_id']}")).status_code == 200
    for action, payload in (("approve", approval), ("decline", None)):
        refused = await world.owner.post(f"{URL}/{proposal_id}/{action}", json=payload)
        assert refused.status_code == 409 and refused.json()["detail"] == "setup_proposal_decided"
    async with world.environment.sessions() as db:
        events = await setup_events(db)
        assert [event.correlation_id for event in events] == [result["setup_id"]]
    world.clock.now = 3589
    assert (await world.owner.get(f"{URL}/{proposal_id}")).json() == result
    world.clock.now = 3590
    assert (await world.owner.get(f"{URL}/{proposal_id}")).status_code == 404


async def test_dedicated_refuses_proposals_before_inspection(world, monkeypatch):
    monkeypatch.setattr(proposals, "setup_layout_check", lambda: Check("blocked", "setup_dedicated_unsupported"))
    response = await world.pane.post(URL, json=REQUEST)
    assert response.status_code == 409 and response.json()["detail"] == "setup_dedicated_unsupported"
    assert not world.inspections
    await assert_not_accepted(world)
