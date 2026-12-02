"""HTTP contracts and boundaries for the short factory read cache."""

import asyncio
from contextvars import ContextVar

import pytest
from fastapi import Header
from sqlalchemy import update

from app.api.v1.deps import factory_read_visibility
from app.main import app
from app.models.database import GithubWorkItem
from app.services import factory_projection_service as projection
from app.services import shared_read_cache as cache_module
from app.services.github_operator_attention_service import github_operator_attention_service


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


async def test_shared_results_separate_verified_visibility(factory_client, monkeypatch):
    # Model two valid views at the projection boundary without exposing a production private field.
    current = ContextVar("test_visibility")
    original = projection.work_list

    async def load(*args):
        value = await original(*args)
        if current.get() == ("operator",):
            row = value.items[0]
            item = row.item.model_copy(update={"issue_title": "synthetic operator-only view"})
            value = value.model_copy(update={"items": [row.model_copy(update={"item": item}), *value.items[1:]]})
        return value

    # A wrapper calls the original credential resolution and records its actual decision.
    async def partition(token: str | None = Header(None, alias="X-Synth-City-Operator-Token")):
        visibility = await factory_read_visibility(token, None, None)
        current.set(visibility)
        return visibility

    monkeypatch.setitem(app.dependency_overrides, factory_read_visibility, partition)
    monkeypatch.setattr(projection, "work_list", load)
    operator = await factory_client.get(WORK_ITEMS, headers={"X-Synth-City-Operator-Token": "synthetic-factory-operator"})
    assert operator.status_code == 200 and "synthetic operator-only view" in operator.text
    for token in ({}, {"X-Synth-City-Operator-Token": "synthetic-invalid-token"}):
        public = await factory_client.get(WORK_ITEMS, headers=token | {"If-None-Match": operator.headers["etag"]})
        assert public.status_code == 200 and "synthetic operator-only view" not in public.text
        assert public.headers["etag"] != operator.headers["etag"]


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
