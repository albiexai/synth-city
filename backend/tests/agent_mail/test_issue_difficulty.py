"""Authenticated difficulty writes through the normal Factory entry points."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.main import app
from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, GithubWorkItem, MailAgentSession, MailExternalActor, TeamDirector,
    TeamGithubScope,
)
from app.models.schemas import MailExternalActorCreate
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services import github_issue_difficulty_service as difficulty_service
from app.services.github_app_auth_service import github_app_auth_service
from app.services.github_client import github_client
from app.utils import peer_process
from tests.agent_mail.test_api import _dispatch_approval_fixture, client  # noqa: F401
from tests.auth_clients import director, member

pytestmark = pytest.mark.asyncio


async def _supervisor_token(db, key):
    """An outside Supervisor's own credential and actor id. No person is the caller of this set-up."""
    created = await external_agent_mail_service.create_actor(
        db, MailExternalActorCreate(actor_key=key, display_name="Supervisor"))
    return created.token, created.actor.id


@pytest_asyncio.fixture
async def difficulty_world(client, db, monkeypatch):
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda _pid, _start: True)
    item, members, tokens = await _dispatch_approval_fixture(db)
    scope = await db.get(TeamGithubScope, item.scope_id)
    team = await db.get(AgentTeamPreset, scope.preset_id)
    team.autonomy_enabled = True
    await db.execute(update(MailAgentSession).where(MailAgentSession.member_id == members[0].id).values(
        wake_enabled=True,
    ))
    item.issue_url = "https://github.com/o/approval/issues/91"
    await db.commit()

    labels = {"bug", "ready"}
    writes = []
    remote = SimpleNamespace(
        fail_delete=False, concurrent_label=None, authorization=[], on_read=None, fail_after_add=False,
    )

    def github(request):
        path = request.url.path
        remote.authorization.append(request.headers.get("authorization"))
        issue = "/repos/o/approval/issues/91"
        if request.method == "GET" and path == issue:
            if remote.on_read is not None:
                remote.on_read()
            return httpx.Response(200, json={
                "number": 91, "html_url": "https://github.com/o/approval/issues/91", "state": "open",
                "updated_at": "2026-11-27T00:00:00Z", "labels": [{"name": name} for name in sorted(labels)],
            })
        if request.method == "POST" and path == issue + "/labels":
            added = json.loads(request.content)["labels"]
            writes.append(("add", added))
            labels.update(added)
            if remote.concurrent_label:
                labels.add(remote.concurrent_label)
            if remote.fail_after_add:
                return httpx.Response(503)
        elif request.method == "DELETE" and path.startswith(issue + "/labels/"):
            name = path.split("/")[-1]
            writes.append(("remove", name))
            if remote.fail_delete:
                return httpx.Response(503)
            labels.discard(name)
        else:
            raise AssertionError(f"Unexpected GitHub request {request.method} {path}")
        return httpx.Response(200, json=[{"name": name} for name in sorted(labels)])

    async with (httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as transport,
                director(app, db, team.id) as person, member(app, db) as reader):
        monkeypatch.setattr(github_client, "_http", transport)
        director_id = await db.scalar(select(TeamDirector.user_id).where(TeamDirector.preset_id == team.id))
        yield SimpleNamespace(
            item=item, scope=scope, team=team, leader=members[0], labels=labels, writes=writes, remote=remote,
            leader_headers={"X-Synth-City-Session-Token": tokens[0]},
            owner_headers={"X-Synth-City-Session-Token": tokens[1]},
            director=person, director_reference=f"user:{director_id}", reader=reader,
            mail_path=f"/api/v1/agent-mail/work-items/{item.id}/difficulty",
            director_path=f"/api/v1/agent-teams/github-work-items/{item.id}/difficulty",
            supervisor_path=f"/api/v1/external/agent-mail/work-items/{item.id}/difficulty",
        )


async def write(client, path, headers, difficulty):
    return await client.put(path, headers=headers, json={"difficulty": difficulty})


@pytest.mark.invariant
async def test_leader_write_is_audited_and_visible(client, db, difficulty_world):
    w = difficulty_world
    denied = await write(client, w.mail_path, w.owner_headers, "high")
    assert denied.status_code == 403 and denied.json()["detail"] == "current_leader_required"
    assert w.writes == []

    applied = await write(client, w.mail_path, w.leader_headers, "medium")
    expected = {"difficulty": "medium", "source": "leader", "actor_reference": f"member:{w.leader.id}"}
    assert applied.status_code == 200 and applied.json() == expected
    assert (await write(client, w.mail_path, w.leader_headers, "medium")).json() == expected
    assert w.labels == {"bug", "ready", "difficulty:medium"}
    assert w.writes == [("add", ["difficulty:medium"])]
    detail = await w.reader.get(f"/api/v1/factory/work-items/{w.item.id}")
    assert detail.status_code == 200
    assert detail.json()["work_item"]["item"]["difficulty_provenance"] == expected
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "issue_difficulty_changed", FactoryAuditEvent.action_outcome == "applied"))).all()
    assert len(events) == 1 and events[0].actor_member_id == w.leader.id
    assert events[0].sanitized_reason == "Difficulty changed from unset to medium."


@pytest.mark.parametrize("source", ["director", "supervisor"])
@pytest.mark.invariant
async def test_privileged_override_wins_even_at_a_lower_tier(client, db, difficulty_world, source):
    w = difficulty_world
    assert (await write(client, w.mail_path, w.leader_headers, "high")).status_code == 200
    if source == "supervisor":
        token, actor_id = await _supervisor_token(db, "difficulty-supervisor")
        caller, headers = client, {"Authorization": f"Bearer {token}"}
        assert (await write(client, w.supervisor_path, headers, "low")).status_code == 403
        w.team.supervisor_actor_id = actor_id
        await db.commit()
        path, reference = w.supervisor_path, f"external_actor:{actor_id}"
    else:
        caller, path, headers, reference = w.director, w.director_path, {}, w.director_reference
        assert (await write(caller, path, w.leader_headers, "low")).status_code == 403
    override = await write(caller, path, headers, "low")
    assert override.status_code == 200 and override.json() == {
        "difficulty": "low", "source": source, "actor_reference": reference,
    }
    assert w.labels == {"bug", "ready", "difficulty:low"}
    before = w.writes.copy()
    refused = await write(client, w.mail_path, w.leader_headers, "medium")
    assert refused.status_code == 409 and refused.json()["detail"] == "difficulty_override_protected"
    assert w.writes == before


@pytest.mark.invariant
async def test_supervisor_revocation_during_label_read_prevents_the_write(client, db, difficulty_world, monkeypatch):
    w = difficulty_world
    token, actor_id = await _supervisor_token(db, "difficulty-revoked")
    w.team.supervisor_actor_id = actor_id
    await db.commit()

    read_labels = difficulty_service._read_labels

    async def revoke_after_read(*args, **kwargs):
        labels = await read_labels(*args, **kwargs)
        async with async_sessionmaker(db.bind)() as writer:
            await writer.execute(update(MailExternalActor).where(MailExternalActor.id == actor_id).values(
                revoked_at=datetime.utcnow(), revoked_by="shared-operator-credential",
            ))
            await writer.commit()
        return labels

    monkeypatch.setattr(difficulty_service, "_read_labels", revoke_after_read)
    response = await write(client, w.supervisor_path, {"Authorization": f"Bearer {token}"}, "low")
    assert response.status_code == 403
    assert response.json()["detail"] == "supervisor_actor_not_bound"
    assert w.writes == []


@pytest.mark.invariant
async def test_external_label_is_protected_without_claiming_an_author(client, db, difficulty_world):
    w = difficulty_world
    w.labels.add("difficulty:high")
    w.item.issue_difficulty = "high"
    await db.commit()
    refused = await write(client, w.mail_path, w.leader_headers, "medium")
    assert refused.status_code == 409 and refused.json()["detail"] == "difficulty_override_protected"
    assert w.writes == []
    detail = await w.reader.get(f"/api/v1/factory/work-items/{w.item.id}")
    assert detail.json()["work_item"]["item"]["difficulty_provenance"] == {
        "difficulty": "high", "source": "github", "actor_reference": None,
    }
    assert (await write(w.director, w.director_path, {}, "low")).status_code == 200
    assert w.labels == {"bug", "ready", "difficulty:low"}


async def test_partial_github_write_clears_applied_provenance(client, db, difficulty_world):
    w = difficulty_world
    assert (await write(client, w.mail_path, w.leader_headers, "high")).status_code == 200
    w.remote.fail_delete = True
    result = await write(client, w.mail_path, w.leader_headers, "low")
    assert result.status_code == 502 and result.json()["detail"] == "difficulty_write_uncertain"
    await db.refresh(w.item)
    assert w.item.issue_difficulty_provenance is None and w.item.issue_difficulty == "high"
    outcomes = (await db.scalars(select(FactoryAuditEvent.action_outcome).where(
        FactoryAuditEvent.event_kind == "issue_difficulty_changed").order_by(FactoryAuditEvent.id))).all()
    assert outcomes == ["applied", "uncertain"]

@pytest.mark.invariant
async def test_same_issue_concurrent_external_label_is_preserved(client, db, difficulty_world):
    w = difficulty_world
    w.remote.concurrent_label = "difficulty:high"
    result = await write(client, w.mail_path, w.leader_headers, "low")
    assert result.status_code == 502 and result.json()["detail"] == "difficulty_write_uncertain"
    assert w.labels == {"bug", "ready", "difficulty:high", "difficulty:low"}
    await db.refresh(w.item)
    assert w.item.issue_difficulty_provenance is None and w.item.issue_difficulty == "high"
    refused = await write(client, w.mail_path, w.leader_headers, "medium")
    assert refused.status_code == 409 and refused.json()["detail"] == "difficulty_override_protected"


@pytest.mark.invariant
async def test_uses_installation_token_for_the_scoped_repository(client, db, difficulty_world, monkeypatch):
    w = difficulty_world
    w.scope.github_auth_mode = "app"
    w.scope.github_app_installation_id = 101
    await db.commit()
    mint = AsyncMock(return_value="test-installation-token")
    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", mint)
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 200
    mint.assert_awaited_once_with(101, "o", "approval", purpose="issue_difficulty")
    assert w.remote.authorization == ["Bearer test-installation-token"] * 3

@pytest.mark.invariant
async def test_rejects_stale_leader_and_wrong_issue_before_github_access(client, db, difficulty_world, monkeypatch):
    w = difficulty_world
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda _pid, _start: False)
    refused = await write(client, w.mail_path, w.leader_headers, "low")
    assert refused.status_code == 401 and refused.json()["detail"] == "session_token_stale"

    w.item.issue_url = "https://github.com/o/different/issues/91"
    await db.commit()
    refused = await write(w.director, w.director_path, {}, "low")
    assert refused.status_code == 409 and refused.json()["detail"] == "difficulty_issue_mismatch"
    assert w.remote.authorization == []


@pytest.mark.invariant
async def test_rotation_between_session_authentication_and_repository_lock_is_refused(
    client, difficulty_world, monkeypatch,
):
    w = difficulty_world
    leader_id = w.leader.id
    lock = difficulty_service._lock_repository

    async def rotate_after_lock(db, scope):
        acquired = await lock(db, scope)
        await db.execute(update(MailAgentSession).where(MailAgentSession.member_id == leader_id).values(
            capability_token_hash="rotated-test-hash",
        ))
        return acquired

    monkeypatch.setattr(difficulty_service, "_lock_repository", rotate_after_lock)
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 403 and result.json()["detail"] == "current_leader_required"
    assert w.remote.authorization == []


@pytest.mark.invariant
async def test_leader_route_checks_session_after_authentication(client, difficulty_world, monkeypatch):
    w = difficulty_world
    # The dependency accepts the token and pane. The route then sees that the pane has ended.
    checks = iter((True, False))
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda _pid, _start: next(checks, True))

    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 401 and result.json()["detail"] == "session_token_stale"
    assert w.remote.authorization == []


@pytest.mark.invariant
async def test_hold_refuses_before_reading_github(client, difficulty_world, monkeypatch):
    w = difficulty_world
    monkeypatch.setattr(difficulty_service, "hold_code", lambda: "operator_hold")
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 409 and result.json()["detail"] == "operator_hold"
    assert w.remote.authorization == []


@pytest.mark.parametrize(("resource", "flag"), [("team", "autonomy_enabled"), ("scope", "enabled")])
@pytest.mark.invariant
async def test_disabled_difficulty_scope_refuses_before_github(client, db, difficulty_world, resource, flag):
    w = difficulty_world
    setattr(getattr(w, resource), flag, False)
    await db.commit()
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 409 and result.json()["detail"] == "autonomy_off"
    assert w.remote.authorization == []


@pytest.mark.invariant
async def test_dispatch_pause_refuses_before_github(client, db, difficulty_world):
    w = difficulty_world
    w.team.dispatch_paused = True
    await db.commit()
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 409 and result.json()["detail"] == "dispatch_paused"
    assert w.remote.authorization == []


@pytest.mark.parametrize(("field", "value"), [
    ("dispatch_status", "verifying"),
    ("ack_received_at", datetime(2026, 11, 27)),
    ("pr_number", 17),
    ("milestone_replaced_at", datetime(2026, 11, 27)),
])
@pytest.mark.invariant
async def test_past_triage_states_refuse_before_github(client, db, difficulty_world, field, value):
    w = difficulty_world
    setattr(w.item, field, value)
    await db.commit()
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 409 and result.json()["detail"] == "difficulty_triage_required"
    assert w.remote.authorization == []


@pytest.mark.parametrize(("authority_change", "before_write_error"), [
    ("session_ended", "leader_unavailable"),
    ("hold_placed", "operator_hold"),
])
@pytest.mark.parametrize("phase", ["read", "write"])
@pytest.mark.invariant
async def test_difficulty_handles_authority_change_during_github_io(
    client, db, difficulty_world, monkeypatch, authority_change, before_write_error, phase,
):
    w = difficulty_world
    leader_id = w.leader.id
    authority_changed = False

    def change_authority():
        nonlocal authority_changed
        authority_changed = True

    if phase == "read":
        w.remote.on_read = change_authority
    else:
        update_labels = github_client.update_issue_difficulty_labels

        async def change_authority_after_write(*args, **kwargs):
            await update_labels(*args, **kwargs)
            change_authority()

        monkeypatch.setattr(github_client, "update_issue_difficulty_labels", change_authority_after_write)

    if authority_change == "session_ended":
        monkeypatch.setattr(peer_process, "pane_is_alive", lambda _pid, _start: not authority_changed)
    else:
        monkeypatch.setattr(difficulty_service, "hold_code", lambda: "operator_hold" if authority_changed else None)

    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert authority_changed
    if phase == "read":
        assert result.status_code == 409 and result.json()["detail"] == before_write_error
        assert w.writes == [] and w.labels == {"bug", "ready"}
    else:
        assert result.status_code == 502 and result.json()["detail"] == "difficulty_write_uncertain"
        assert w.writes == [("add", ["difficulty:medium"])]
        assert w.labels == {"bug", "ready", "difficulty:medium"}
        await db.refresh(w.item)
        assert w.item.issue_difficulty == "medium"
        assert w.item.issue_difficulty_provenance is None
        event = (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "issue_difficulty_changed",
        ))).one()
        assert event.action_outcome == "uncertain" and event.actor_member_id == leader_id


@pytest.mark.invariant
async def test_changed_target_after_repository_lock_is_refused(client, difficulty_world, monkeypatch):
    w = difficulty_world
    work_item_id = w.item.id
    lock = difficulty_service._lock_repository

    async def change_attempt_after_lock(db, scope):
        acquired = await lock(db, scope)
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == work_item_id).values(
            dispatch_nonce="new-test-attempt",
        ))
        return acquired

    monkeypatch.setattr(difficulty_service, "_lock_repository", change_attempt_after_lock)
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 409 and result.json()["detail"] == "difficulty_target_changed"
    assert w.remote.authorization == []


async def test_failed_label_write_stays_uncertain_when_readback_matches(client, db, difficulty_world):
    w = difficulty_world
    w.remote.fail_after_add = True
    result = await write(client, w.mail_path, w.leader_headers, "medium")
    assert result.status_code == 502 and result.json()["detail"] == "difficulty_write_uncertain"
    assert w.labels == {"bug", "ready", "difficulty:medium"}
    await db.refresh(w.item)
    assert w.item.issue_difficulty == "medium" and w.item.issue_difficulty_provenance is None
    outcomes = (await db.scalars(select(FactoryAuditEvent.action_outcome).where(
        FactoryAuditEvent.event_kind == "issue_difficulty_changed"))).all()
    assert outcomes == ["uncertain"]


async def test_override_keeps_existing_requested_label(client, difficulty_world):
    w = difficulty_world
    w.labels.update({"difficulty:low", "difficulty:high"})
    result = await write(w.director, w.director_path, {}, "low")
    assert result.status_code == 200 and result.json()["difficulty"] == "low"
    assert w.writes == [("remove", "difficulty:high")]
    assert w.labels == {"bug", "ready", "difficulty:low"}


@pytest.mark.parametrize("remote_phase", ["read", "write", "readback"])
async def test_difficulty_github_io_allows_another_sqlite_writer(tmp_path, monkeypatch, remote_phase):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'difficulty.db'}", connect_args={"timeout": 0.2},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    paused = asyncio.Event()
    resume = asyncio.Event()
    labels = set()

    async def pause_at(phase):
        if phase == remote_phase:
            paused.set()
            await resume.wait()

    async def get_issue(*args, **kwargs):
        await pause_at("readback" if labels else "read")
        return {"state": "open", "labels": [{"name": label} for label in labels]}

    async def set_labels(*args, requested, **kwargs):
        await pause_at("write")
        labels.add(requested)

    monkeypatch.setattr(github_client, "get_issue", get_issue)
    monkeypatch.setattr(github_client, "update_issue_difficulty_labels", set_labels)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            item, _, _ = await _dispatch_approval_fixture(db)
            scope = await db.get(TeamGithubScope, item.scope_id)
            team = await db.get(AgentTeamPreset, scope.preset_id)
            team.autonomy_enabled = True
            item.issue_url = "https://github.com/o/approval/issues/91"
            await db.commit()

            request = asyncio.create_task(
                difficulty_service.set_issue_difficulty(db, item.id, "medium", source="director")
            )
            try:
                await asyncio.wait_for(paused.wait(), timeout=10)
                async with sessions() as writer:
                    await writer.execute(
                        update(AgentTeamPreset).where(AgentTeamPreset.id == team.id).values(name="Concurrent writer")
                    )
                    await writer.commit()
            finally:
                resume.set()
                result = await request

            assert result.difficulty == "medium"
            await db.refresh(team)
            assert team.name == "Concurrent writer"
    finally:
        await engine.dispose()
