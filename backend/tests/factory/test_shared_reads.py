"""HTTP contracts and boundaries for the short factory read cache."""

import asyncio
from contextvars import ContextVar
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import Depends, Header
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import factory_read_visibility
from app.config import settings
from app.database import get_db
from app import main
from app.main import app
from app.models.database import GithubWorkItem, MailAgentSession, OperationsFinding
from app.models.schemas import AgentActivityObservation
from app.services import agent_activity_service as activity
from app.services import factory_projection_service as projection
from app.services import heavy_read_admission as admission_module
from app.services import shared_read_cache as cache_module
from app.services.agent_mail_service import agent_mail_service
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.operations_health_service import TEAM_SUMMARY_OVERLOAD, operations_health_service
from app.utils import peer_process


pytestmark = pytest.mark.asyncio
WORK_ITEMS = "/api/v1/factory/work-items"


async def test_equivalent_work_reads_fly_once_and_honor_conditional_requests(factory_client, monkeypatch):
    original = projection.work_list
    read = cache_module.shared_read_cache._read
    entered, all_waiting, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0
    requests_started = 0

    async def share(*args):
        nonlocal requests_started
        requests_started += 1
        if requests_started == 10:
            all_waiting.set()
        return await read(*args)

    async def load(*args):
        nonlocal calls
        calls += 1
        entered.set()
        await finish.wait()
        return await original(*args)

    monkeypatch.setattr(projection, "work_list", load)
    monkeypatch.setattr(cache_module.shared_read_cache, "_read", share)
    first = asyncio.create_task(factory_client.get(WORK_ITEMS))
    await asyncio.wait_for(entered.wait(), 2)
    requests = [asyncio.create_task(factory_client.get(f"{WORK_ITEMS}?limit=050&category=all")) for _ in range(9)]
    await asyncio.wait_for(all_waiting.wait(), 4)
    finish.set()
    responses = await asyncio.wait_for(asyncio.gather(first, *requests), 5)
    assert calls == 1
    body = responses[0].content
    tag = responses[0].headers["etag"]
    assert all(r.status_code == 200 and r.content == body and r.headers["etag"] == tag for r in responses)
    cached = await factory_client.get(WORK_ITEMS, headers={"If-None-Match": f'"other,tag", W/{tag}'})
    assert cached.status_code == 304 and cached.content == b"" and cached.headers["etag"] == tag
    assert calls == 1
    cursor = responses[0].json()["next_cursor"]
    page = await factory_client.get(WORK_ITEMS, params={"cursor": cursor}, headers={"If-None-Match": tag})
    assert page.status_code == 200 and page.content != body and calls == 2


async def test_shared_results_separate_verified_visibility(factory_client, factory_store, monkeypatch):
    operator_token = "synthetic-factory-operator"
    session_views = {"synthetic-session-a": "member A view", "synthetic-session-b": "member B view"}
    panes = set()
    async with factory_store.maker() as db:
        for token, slot_id in zip(session_views, factory_store.ids.owners, strict=True):
            session = await db.scalar(select(MailAgentSession).where(MailAgentSession.team_slot_id == slot_id))
            session.capability_token_hash = agent_mail_service.hash_capability_token(token)
            panes.add((session.bound_pane_pid, session.bound_pane_proc_start))
        await db.commit()

    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda pid, start: (pid, start) in panes)
    monkeypatch.setattr(cache_module, "monotonic", lambda: 0.0)
    current_view = ContextVar("test_view")
    original = projection.work_list
    computations = 0

    async def load(*args):
        nonlocal computations
        computations += 1
        value = await original(*args)
        row = value.items[0]
        item = row.item.model_copy(update={"issue_title": current_view.get()})
        return value.model_copy(update={"items": [row.model_copy(update={"item": item}), *value.items[1:]]})

    async def partition(
        operator: str | None = Header(None, alias="X-Synth-City-Operator-Token"),
        session: str | None = Header(None, alias="X-Synth-City-Session-Token"),
        db: AsyncSession = Depends(get_db),
    ):
        # Model fixture views independently of the cache key returned by the real dependency.
        current_view.set("operator view" if operator == operator_token else session_views.get(session, "public view"))
        return await factory_read_visibility(operator, session, db)

    monkeypatch.setitem(app.dependency_overrides, factory_read_visibility, partition)
    monkeypatch.setattr(projection, "work_list", load)
    requests = [({"X-Synth-City-Operator-Token": operator_token}, "operator view")]
    requests += [({"X-Synth-City-Session-Token": token}, view) for token, view in session_views.items()]
    requests.append(({}, "public view"))
    tags = []
    for credentials, view in requests:
        response = await factory_client.get(WORK_ITEMS, headers=credentials)
        assert response.status_code == 200
        assert response.json()["items"][0]["item"]["issue_title"] == view
        assert response.headers["etag"] not in tags
        tags.append(response.headers["etag"])

    for header in ("X-Synth-City-Operator-Token", "X-Synth-City-Session-Token"):
        response = await factory_client.get(WORK_ITEMS, headers={header: "synthetic-invalid-token"})
        assert response.status_code == 200
        assert response.json()["items"][0]["item"]["issue_title"] == "public view"
        assert response.headers["etag"] == tags[-1]
    assert computations == len(requests), "Invalid credentials must reuse the public cache entry."


async def test_shared_results_expire_five_seconds_after_the_read(factory_client, factory_store, monkeypatch):
    now = 0.0
    monkeypatch.setattr(cache_module, "monotonic", lambda: now)
    initial = await factory_client.get(WORK_ITEMS)
    item_id = initial.json()["items"][0]["item"]["id"]
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(issue_title="Changed"))
        await db.commit()
    now = 4.9
    early = await factory_client.get(WORK_ITEMS, headers={"If-None-Match": initial.headers["etag"]})
    assert early.status_code == 304 and early.content == b""
    now = 5.0
    refreshed = await factory_client.get(WORK_ITEMS, headers={"If-None-Match": initial.headers["etag"]})
    assert refreshed.status_code == 200 and refreshed.headers["etag"] != initial.headers["etag"]
    assert refreshed.json()["items"][0]["item"]["issue_title"] == "Changed"
    invalid = await factory_client.get(f"{WORK_ITEMS}/0", headers={"If-None-Match": "*"})
    assert invalid.status_code == 422 and "etag" not in invalid.headers


async def test_a_cancelled_producer_releases_waiters_and_failures_are_not_cached():
    cache = cache_module.SharedReadCache()
    key = {"database": "fixture", "visibility": "public", "query": "overview", "condition": ""}
    reading = asyncio.Event()

    async def slow():
        reading.set()
        await asyncio.Future()

    async def succeed():
        return {"current": True}

    first = asyncio.create_task(cache.response(**key, load=slow))
    await asyncio.wait_for(reading.wait(), 2)
    waiting = asyncio.create_task(cache.response(**key, load=succeed))
    detached = asyncio.create_task(cache.response(**key, load=succeed))
    await asyncio.sleep(0)
    detached.cancel()
    with pytest.raises(asyncio.CancelledError):
        await detached
    assert not first.done()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    response = await asyncio.wait_for(waiting, 2)
    assert response.body == b'{"current":true}'

    async def fail():
        raise RuntimeError("fixture failure")

    key["query"] = "failure"
    with pytest.raises(RuntimeError, match="fixture failure"):
        await cache.response(**key, load=fail)
    assert (await cache.response(**key, load=succeed)).status_code == 200


async def test_human_action_templates_reobserve_even_with_a_conditional_panel_read(factory_client, monkeypatch):
    calls = []

    async def observe(_db, preset_id, *, include_templates):
        calls.append((preset_id, include_templates))
        return {"observation": len(calls)}

    monkeypatch.setattr(github_operator_attention_service, "summary", observe)
    path = "/api/v1/agent-teams/presets/1/human-actions"
    panel = await factory_client.get(path)
    condition = {"If-None-Match": panel.headers["etag"]}
    cached = await factory_client.get(path, headers=condition)
    assert cached.status_code == 304 and cached.content == b"" and cached.headers["cache-control"] == "no-store"
    for n in (2, 3):
        fresh = await factory_client.get(f"{path}?include_templates=true", headers=condition)
        assert fresh.status_code == 200 and fresh.json() == {"observation": n}
        assert "etag" not in fresh.headers and fresh.headers["cache-control"] == "no-store"
    assert calls == [(1, False), (1, True), (1, True)]


def _read_admission(monkeypatch, store):
    admission = admission_module.HeavyReadAdmission()
    monkeypatch.setattr(cache_module, "heavy_read_admission", admission)
    monkeypatch.setattr(main, "heavy_read_admission", admission)
    monkeypatch.setattr(operations_health_service, "_session", store.maker)
    return admission


async def _mail_tokens(store, monkeypatch):
    panes = set()
    tokens = []
    async with store.maker() as db:
        for index, slot_id in enumerate(store.ids.owners):
            session = await db.scalar(select(MailAgentSession).where(MailAgentSession.team_slot_id == slot_id))
            token = f"synthetic-admission-session-{index}"
            session.capability_token_hash = agent_mail_service.hash_capability_token(token)
            session.last_seen_at = datetime.now(timezone.utc).replace(tzinfo=None)
            panes.add((session.bound_pane_pid, session.bound_pane_proc_start))
            tokens.append(token)
        await db.commit()
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda pid, start: (pid, start) in panes)
    return tokens


async def test_heavy_read_budgets_partition_verified_clients_and_refill(factory_client, factory_store, monkeypatch):
    _read_admission(monkeypatch, factory_store)
    now = 0.0
    monkeypatch.setattr(admission_module, "monotonic", lambda: now)
    monkeypatch.setattr(settings, "factory_read_burst", 1)
    monkeypatch.setattr(settings, "factory_read_requests_per_second", 0.5)
    token_a, token_b = await _mail_tokens(factory_store, monkeypatch)

    anonymous = await factory_client.get(WORK_ITEMS)
    assert anonymous.status_code == 200
    for header in (
        {"X-Synth-City-Session-Token": "synthetic-invalid"},
        {"X-Synth-City-Operator-Token": "synthetic-invalid", "X-Forwarded-For": "192.0.2.120"},
    ):
        denied = await factory_client.get(WORK_ITEMS, headers={**header, "If-None-Match": anonymous.headers["etag"]})
        assert denied.status_code == 429 and denied.headers["retry-after"] == "2"
        assert denied.json()["detail"] == "read_budget_exceeded"

    transport = httpx.ASGITransport(app=app, client=("192.0.2.120", 51000))
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as other:
        assert (await other.get(WORK_ITEMS)).status_code == 200

    for credentials in (
        {"X-Synth-City-Session-Token": token_a},
        {"X-Synth-City-Session-Token": token_b},
        {"X-Synth-City-Operator-Token": "synthetic-factory-operator"},
    ):
        assert (await factory_client.get(WORK_ITEMS, headers=credentials)).status_code == 200
        assert (await factory_client.get(WORK_ITEMS, headers=credentials)).status_code == 429
    now = 2.0
    assert (await factory_client.get(WORK_ITEMS, headers={"If-None-Match": anonymous.headers["etag"]})).status_code == 304


async def test_heavy_read_pool_refuses_fourth_producer(factory_client, factory_store, monkeypatch):
    _read_admission(monkeypatch, factory_store)
    monkeypatch.setattr(settings, "factory_read_concurrency", 3)
    entered, finish = asyncio.Event(), asyncio.Event()
    original = projection.work_list
    started = 0

    async def hold_first_three(*args):
        nonlocal started
        started += 1
        if started == 3:
            entered.set()
        if started <= 3:
            await finish.wait()
        return await original(*args)

    monkeypatch.setattr(projection, "work_list", hold_first_three)
    fourth_url = f"{WORK_ITEMS}?limit=13"
    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            producers = [
                group.create_task(factory_client.get(WORK_ITEMS, params={"limit": limit}))
                for limit in (10, 11, 12)
            ]
            await entered.wait()
            assert all(not producer.done() for producer in producers)
            denied = await factory_client.get(fourth_url)
            assert denied.status_code == 429
            assert denied.json()["detail"] == "read_pool_busy"
            assert denied.headers["retry-after"] == "1"
            assert started == 3
            finish.set()
        assert all(producer.result().status_code == 200 for producer in producers)
        assert (await factory_client.get(fourth_url)).status_code == 200
        assert started == 4


async def test_critical_mail_and_owner_latency_under_saturated_heavy_reads(factory_client, factory_store, monkeypatch):
    _read_admission(monkeypatch, factory_store)
    monkeypatch.setattr(settings, "factory_read_concurrency", 1)
    tokens = await _mail_tokens(factory_store, monkeypatch)
    ids = factory_store.ids
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, ids.by_status["dispatched"])
        team_index = ids.scopes.index(item.scope_id)
        assert team_index < len(ids.teams)
    owner_url = f"/api/v1/agent-teams/presets/{ids.teams[team_index]}/summary"
    templates_url = f"/api/v1/agent-teams/presets/{ids.teams[team_index]}/human-actions?include_templates=true"

    async def no_nudge(*args, **kwargs):
        return []

    original_attention = github_operator_attention_service.summary

    async def templates(db, preset_id, *, include_templates=False, **filters):
        if include_templates:
            return {"preset_id": preset_id}
        return await original_attention(db, preset_id, **filters)

    def observe(slot_id, _provider, _session_id, _bindings, _duplicate, now, **_):
        return AgentActivityObservation(slot_id=slot_id, state="idle", reason="native_turn_completed", observed_at=now)

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", no_nudge)
    monkeypatch.setattr(activity, "_observe", observe)
    monkeypatch.setattr(github_operator_attention_service, "summary", templates)
    warm = await factory_client.get(f"{WORK_ITEMS}?limit=10")
    assert warm.status_code == 200
    entered, finish = asyncio.Event(), asyncio.Event()
    original = projection.work_list

    async def slow(*args):
        entered.set()
        await finish.wait()
        return await original(*args)

    monkeypatch.setattr(projection, "work_list", slow)
    producer = asyncio.create_task(factory_client.get(f"{WORK_ITEMS}?limit=11"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        async with asyncio.timeout(10):
            denied = await factory_client.get(f"{WORK_ITEMS}?limit=12")
            assert denied.status_code == 429 and denied.json()["detail"] == "read_pool_busy"
            assert denied.headers["retry-after"] == "1"
            cached = await factory_client.get(f"{WORK_ITEMS}?limit=10", headers={"If-None-Match": warm.headers["etag"]})
            assert cached.status_code == 304
            mail = await factory_client.post("/api/v1/agent-mail/messages", json={
                "recipient_member_id": ids.members[2 * team_index], "body_markdown": "Synthetic latency probe",
            }, headers={"X-Synth-City-Session-Token": tokens[team_index]})
            assert mail.status_code == 200, mail.text
            owner = await factory_client.get(owner_url, params={"work_item_id": item.id, "force": "true"})
            assert owner.status_code == 200, owner.text
            assert not any(reason["code"] == "observation_timeout" for reason in owner.json()["coverage_reason"])
            assert (await factory_client.get(templates_url)).status_code == 200
            assert not producer.done()
    finally:
        producer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await producer
    finish.set()
    assert (await factory_client.get(f"{WORK_ITEMS}?limit=12")).status_code == 200


async def test_open_overload_tightens_admission_and_resolves(factory_client, factory_store, monkeypatch):
    _read_admission(monkeypatch, factory_store)
    now = 0.0
    monkeypatch.setattr(admission_module, "monotonic", lambda: now)
    monkeypatch.setattr(settings, "factory_read_burst", 2)
    monkeypatch.setattr(settings, "factory_read_requests_per_second", 1)
    monkeypatch.setattr(settings, "factory_read_overload_factor", 0.5)

    normal = (await factory_client.get("/health")).json()["read_admission"]
    assert normal == {"overloaded": False, "max_concurrent": 3, "requests_per_second": 1.0,
                      "burst": 2, "retry_after_seconds": 1}
    async with factory_store.maker() as db:
        db.add(OperationsFinding(kind=TEAM_SUMMARY_OVERLOAD, subject="team:1", detail="Synthetic overload"))
        await db.commit()

    now = 2.0
    # Admission sees the durable finding even before /health is called.
    assert (await factory_client.get(WORK_ITEMS)).status_code == 200
    denied = await factory_client.get(WORK_ITEMS)
    assert denied.status_code == 429 and denied.headers["retry-after"] == "2"
    health = (await factory_client.get("/health")).json()
    assert TEAM_SUMMARY_OVERLOAD in health["reasons"]
    assert health["read_admission"] == {**normal, "requests_per_second": 0.5, "burst": 1,
                                        "retry_after_seconds": 2, "overloaded": True}

    async with factory_store.maker() as db:
        await db.execute(update(OperationsFinding).where(OperationsFinding.kind == TEAM_SUMMARY_OVERLOAD)
                         .values(status="resolved"))
        await db.commit()
    now = 4.0
    assert (await factory_client.get(WORK_ITEMS)).status_code == 200
    assert (await factory_client.get(WORK_ITEMS)).status_code == 200
    assert (await factory_client.get(WORK_ITEMS)).headers["retry-after"] == "1"
    assert (await factory_client.get("/health")).json()["read_admission"] == normal
