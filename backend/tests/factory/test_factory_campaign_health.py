"""#1256: the read-only health route behind the Overview campaign health block."""
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database import get_db
from app.main import app
from app.models.database import CampaignSnapshot, GithubWorkItem
from app.models.schemas import FactoryMetricSample
from app.services.campaign_cost_service import CampaignCost, UnattributedCost
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.test_campaign_record import db, isolated_snapshot_state, world  # noqa: F401  (fixtures)
from tests.factory.test_factory_campaign_bottlenecks import _rankings

pytestmark = pytest.mark.asyncio
PATH = "/api/v1/factory/campaigns"
START = datetime(2026, 11, 26, 8)
CUTOFF = START + timedelta(hours=10)
ROUTE_TEST_BUDGET = 10.0


@pytest_asyncio.fixture(autouse=True)
async def fresh_cache(db, monkeypatch):
    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", ROUTE_TEST_BUDGET)
    async with isolated_snapshot_state():
        yield


@pytest_asyncio.fixture
async def client(db):
    async def use_fixture_db():
        yield db

    app.dependency_overrides[get_db] = use_fixture_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)


def _item_time():
    band = snapshots.BandRow(band="0-100", items=5, timed=4, median_seconds=2280.0, p85_seconds=4260.0,
                             small_sample=True, coverage="full", unknown_reasons=[])
    return snapshots.ItemTimeSection(items=5, timed=4, coverage="full", unknown_reasons=[], bands=[band])


def _snapshot(campaign, **extra):
    return snapshots.Snapshot(campaign_id=campaign.id, selector=campaign.selector, started_at=START, as_of=CUTOFF,
                              calculation_version=snapshots.CALCULATION_VERSION, metrics=[], recorded_coverage=[],
                              item_time=_item_time(), bottlenecks=_rankings(CUTOFF), **extra)


async def _campaign(db, world):
    return await campaigns.start(db, world.team, "label:v4.4", started_at=START, actor={"actor_kind": "operator"})


async def _finish(db, campaign, payload):
    campaign.status = "finished"
    campaign.finished_at = CUTOFF
    if payload is not None:
        db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version=snapshots.CALCULATION_VERSION,
                                payload=payload, created_by="operator"))
    await db.commit()


async def test_a_live_campaign_reports_item_time_the_window_and_an_unrecorded_cost(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    builder = AsyncMock(return_value=_snapshot(campaign))
    monkeypatch.setattr(snapshots, "_build", builder)
    result = await client.get(f"{PATH}/{campaign.id}/health")
    assert result.status_code == 200
    data = result.json()
    assert (data["campaign_id"], data["source"], data["as_of"]) == (campaign.id, "live", CUTOFF.isoformat())
    band = data["item_time"]["bands"][0]
    assert (band["band"], band["timed"], band["median_seconds"], band["p85_seconds"], band["small_sample"]) == (
        "0-100", 4, 2280.0, 4260.0, True)
    # No snapshot has a cost section yet: unavailable with the reason, never zero.
    assert data["cost"] == {"value_usd": None, "coverage": "unavailable", "members_total": None, "members_known": None,
                            "unknown_members": [], "prices_as_of": None, "reasons": ["cost_not_recorded"]}
    assert (data["bottleneck"]["label"], data["bottleneck"]["window"]) == ("Last 4 hours", "last_four_hours")
    assert data["item_time_reason"] is None and data["bottleneck_reason"] is None


async def test_live_health_and_list_project_only_the_fields_they_expose(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    cutoff = CUTOFF.replace(tzinfo=timezone(timedelta(hours=2)))
    snapshot = _snapshot(
        campaign, actor_labels={"member:57": "Fixture reviewer"},
        repositories=[
            snapshots.SnapshotRepository(repo="o/a1", issues=7, complete=True),
            snapshots.SnapshotRepository(repo="o/a2", issues=None, complete=False, cutoff_gaps=["cutoff_gap"]),
        ],
        cost=CampaignCost(value_usd=5.75, coverage="partial", members_total=2, members_known=1,
                          unattributed=UnattributedCost(events=2, value_usd=0.25, reasons=["fixture_gap"])),
    ).model_copy(update={"as_of": cutoff, "metrics": [
        FactoryMetricSample(name="merged", counting_unit="issue", value=3,
                            coverage="partial", unknown_count=1, unknown_reasons=["delivery_history_missing"]),
        FactoryMetricSample(name="issues_in_scope", counting_unit="issue", value=7),
        FactoryMetricSample(name="merged", counting_unit="issue", value=99),
    ]})

    def refuse_snapshot_dump(*_args, **_kwargs):
        raise AssertionError("Poll projections must not dump the full live snapshot")

    monkeypatch.setattr(snapshots, "read_live_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(snapshots, "cached_snapshot", lambda _id: snapshot)
    monkeypatch.setattr(snapshots.Snapshot, "model_dump", refuse_snapshot_dump)
    health = await client.get(f"{PATH}/{campaign.id}/health")
    listed = await client.get(PATH)
    assert health.status_code == listed.status_code == 200
    data = health.json()
    assert data["as_of"] == cutoff.isoformat()
    assert data["item_time"] == snapshot.item_time.model_dump(mode="json")
    assert data["bottleneck"] == snapshot.bottlenecks.last_four_hours.model_dump(mode="json")
    assert data["actor_labels"] == snapshot.actor_labels
    assert data["cost"] == {"value_usd": 5.75, "coverage": "partial", "members_total": 2, "members_known": 1,
                            "unknown_members": [], "prices_as_of": None, "reasons": [],
                            "unattributed": {"events": 2, "value_usd": 0.25, "reasons": ["fixture_gap"]}}
    row, = listed.json()["campaigns"]
    assert row["source"] == {"kind": "live", "as_of": (CUTOFF - timedelta(hours=2)).isoformat(), "frozen_at": None}
    assert row["merged"] == {"value": 3, "reason": None, "coverage": "partial", "unknown_count": 1,
                             "reasons": ["delivery_history_missing"]}
    assert row["in_scope"]["value"] == 7
    assert row["repositories"] == [{"repo": "o/a1", "issues": 7, "reason": None},
                                   {"repo": "o/a2", "issues": None, "reason": "cutoff_gap"}]


async def test_snapshot_isolation_discards_a_build_from_a_closed_loop(monkeypatch):
    async def earlier_build():
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        return task

    task = await asyncio.to_thread(asyncio.run, earlier_build())
    monkeypatch.setattr(snapshots, "_live_build", ((), task))
    async with isolated_snapshot_state():
        assert snapshots._live_build is None


async def test_snapshot_isolation_drains_a_detached_build_before_the_next_route_read(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    snapshot = _snapshot(campaign)
    health_url = f"{PATH}/{campaign.id}/health"
    page_url = f"{PATH}/{campaign.id}/snapshot"
    started = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def unfinished_build(*args, repository=None, **kwargs):
        if repository is not None:
            return snapshot
        started.set()
        try:
            await release.wait()
            return snapshot
        finally:
            stopped.set()

    monkeypatch.setattr(snapshots, "_build", unfinished_build)
    try:
        async with isolated_snapshot_state():
            with monkeypatch.context() as short_budget:
                short_budget.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 0.02)
                assert (await client.get(health_url)).json()["source"] == "building"
            await asyncio.wait_for(started.wait(), timeout=ROUTE_TEST_BUDGET)

        async with isolated_snapshot_state():
            response = await client.get(page_url, params={"repository": "o/a1"})
            assert response.status_code == 200 and response.json()["source"] == "live"
            assert stopped.is_set()
    finally:
        release.set()
        if started.is_set():
            await asyncio.wait_for(stopped.wait(), timeout=ROUTE_TEST_BUDGET)


async def test_snapshot_isolation_reports_an_unconsumed_detached_failure(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    release = asyncio.Event()
    failure = RuntimeError("detached build failed")

    async def failing_build(*args):
        await release.wait()
        raise failure

    monkeypatch.setattr(snapshots, "_build", failing_build)
    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 0.02)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(isolated_snapshot_state())
        response = await client.get(f"{PATH}/{campaign.id}/health")
        assert response.status_code == 200 and response.json()["source"] == "building"
        _, task = snapshots._live_build
        release.set()
        done, _ = await asyncio.wait((task,), timeout=ROUTE_TEST_BUDGET)
        assert task in done
        assert task.exception() is failure
        with pytest.raises(AssertionError, match="1 detached snapshot build failure"):
            await stack.aclose()


@pytest.mark.parametrize("rebuild", ["record_change", "expiry"])
async def test_cold_health_and_page_reads_share_one_build_and_return_while_it_runs(db, world, client, monkeypatch, rebuild):
    campaign = await _campaign(db, world)
    campaign_id = campaign.id
    result = _snapshot(campaign)
    result._ready_to_finish = True
    clock = 0.0
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    started = asyncio.Event()
    repository_started = asyncio.Event()
    release = asyncio.Event()

    async def request_db():
        async with sessions() as session:
            yield session

    async def cold_build(worker_db, campaign, client, as_of, observed_at, *, repository=None):
        assert worker_db is not db
        if repository is None:
            started.set()
        else:
            assert release.is_set()
            repository_started.set()
        await release.wait()
        return result.model_copy(update={"as_of": as_of})

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 0.02)
    monkeypatch.setattr(snapshots, "_clock", lambda: clock)
    builder = AsyncMock(side_effect=cold_build)
    monkeypatch.setattr(snapshots, "_build", builder)
    health_url = f"{PATH}/{campaign_id}/health"
    page_url = f"{PATH}/{campaign_id}/snapshot"
    repository_query = {"repository": "o/a1"}

    async def read_until_live(url, *, params=None):
        async with asyncio.timeout(ROUTE_TEST_BUDGET):
            while True:
                response = await client.get(url, params=params)
                assert response.status_code == 200
                data = response.json()
                if data["source"] == "live":
                    return data
                await asyncio.sleep(0.005)

    try:
        pending = await asyncio.wait_for(asyncio.gather(*(
            client.get(url) for url in (health_url, page_url, health_url, page_url))), timeout=ROUTE_TEST_BUDGET)
        await asyncio.wait_for(started.wait(), timeout=ROUTE_TEST_BUDGET)
        assert builder.await_count == 1
        assert all(response.status_code == 200 and response.json()["source"] == "building" for response in pending)
        health, page = (response.json() for response in pending[:2])
        assert health["item_time"] is None and health["item_time_reason"] == "snapshot_building"
        assert health["cost"]["value_usd"] is None and health["cost"]["reasons"] == ["snapshot_building"]
        assert page["snapshot"] is None and page["reason"] == "snapshot_building"
        assert page["ready_to_finish"] is None

        for _ in range(2):
            other = await client.get(page_url, params=repository_query)
            assert other.json()["source"] == "building" and builder.await_count == 1

        release.set()
        await asyncio.wait_for(repository_started.wait(), timeout=ROUTE_TEST_BUDGET)
        async with asyncio.timeout(ROUTE_TEST_BUDGET):
            while snapshots.cached_snapshot(campaign_id) is None:
                await asyncio.sleep(0.005)
        health, page = await asyncio.gather(client.get(health_url), client.get(page_url))
        assert health.json()["source"] == page.json()["source"] == "live"
        assert health.json()["item_time"]["items"] == 5
        assert page.json()["snapshot"]["campaign_id"] == campaign_id
        assert builder.await_count == 2
        prior_page = await read_until_live(page_url)
        prior_repo = await read_until_live(page_url, params=repository_query)
        assert prior_page["ready_to_finish"] is True

        if rebuild == "record_change":
            item = await db.get(GithubWorkItem, world.items[("a1", 1)])
            item.dispatch_status = "dispatched"
            await db.commit()
        else:
            clock += snapshots.CACHE_SECONDS + 1
        started.clear()
        repository_started.clear()
        release.clear()
        rebuilding = (await client.get(page_url)).json()
        await asyncio.wait_for(started.wait(), timeout=ROUTE_TEST_BUDGET)
        waiting_repo = (await client.get(page_url, params=repository_query)).json()
        rebuilding_health = (await client.get(health_url)).json()
        assert builder.await_count == 3
        assert rebuilding["source"] == waiting_repo["source"] == rebuilding_health["source"] == "live"
        assert rebuilding["snapshot"]["as_of"] == rebuilding_health["as_of"] == prior_page["snapshot"]["as_of"]
        assert waiting_repo["snapshot"]["as_of"] == prior_repo["snapshot"]["as_of"]
        assert rebuilding["ready_to_finish"] is None

        release.set()
        await asyncio.wait_for(repository_started.wait(), timeout=ROUTE_TEST_BUDGET)
        async with asyncio.timeout(ROUTE_TEST_BUDGET):
            while True:
                new_repo = await read_until_live(page_url, params=repository_query)
                if new_repo["snapshot"]["as_of"] > prior_repo["snapshot"]["as_of"]:
                    break
                await asyncio.sleep(0.005)
        refreshed = await read_until_live(page_url)
        assert refreshed["snapshot"]["as_of"] > prior_page["snapshot"]["as_of"]
        assert refreshed["ready_to_finish"] is True
        assert builder.await_count == 4
    finally:
        release.set()
        await snapshots.stop_live_snapshot_reads()


@pytest.mark.parametrize("outcome", ["missing_repository", "shutdown"])
async def test_detached_campaign_build_preserves_failures_and_shutdown(db, world, client, monkeypatch, outcome):
    campaign = await _campaign(db, world)
    url = f"{PATH}/{campaign.id}/snapshot"
    started = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def cold_build(*args, repository=None, **kwargs):
        started.set()
        try:
            await release.wait()
            raise snapshots.RepositoryNotInCampaign(repository)
        finally:
            stopped.set()

    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 0.02)
    monkeypatch.setattr(snapshots, "_build", cold_build)
    try:
        first = await asyncio.wait_for(client.get(url, params={"repository": "example/missing"}), timeout=ROUTE_TEST_BUDGET)
        assert first.json()["source"] == "building"
        await asyncio.wait_for(started.wait(), timeout=ROUTE_TEST_BUDGET)
        if outcome == "shutdown":
            await asyncio.wait_for(snapshots.stop_live_snapshot_reads(), timeout=ROUTE_TEST_BUDGET)
            assert stopped.is_set()
        else:
            release.set()
            await asyncio.wait_for(stopped.wait(), timeout=ROUTE_TEST_BUDGET)
            async with asyncio.timeout(ROUTE_TEST_BUDGET):
                while True:
                    second = await client.get(url, params={"repository": "example/missing"})
                    if second.status_code != 200 or second.json()["source"] != "building":
                        break
                    await asyncio.sleep(0.005)
            assert second.status_code == 404
            assert second.json()["detail"] == "repository_not_in_campaign"
    finally:
        release.set()
        await snapshots.stop_live_snapshot_reads()


async def test_a_frozen_campaign_reads_its_version_and_never_builds_a_snapshot(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json") | {"cost": {
        "value_usd": 412.5, "coverage": "partial", "members_total": 7, "members_known": 6,
        "unknown_members": [{"member": "B3", "reason": "harness_not_read"}], "prices_as_of": "2026-11-15",
        "reasons": ["member_unknown"]}}
    await _finish(db, campaign, payload)
    builder = AsyncMock(side_effect=AssertionError("a frozen read builds nothing"))
    monkeypatch.setattr(snapshots, "_build", builder)
    data = (await client.get(f"{PATH}/{campaign.id}/health")).json()
    assert data["source"] == "frozen" and builder.await_count == 0
    # #1250 writes the section; the route passes it through and nothing else has to change.
    assert data["cost"] == {"value_usd": 412.5, "coverage": "partial", "members_total": 7, "members_known": 6,
                            "unknown_members": [{"member": "B3", "reason": "harness_not_read"}],
                            "prices_as_of": "2026-11-15", "reasons": ["member_unknown"]}
    assert data["item_time"]["timed"] == 4 and data["bottleneck"]["label"] == "Last 4 hours"


async def test_a_finished_campaign_without_a_snapshot_is_unavailable_with_reasons(db, world, client):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, None)
    data = (await client.get(f"{PATH}/{campaign.id}/health")).json()
    assert (data["source"], data["as_of"], data["item_time"], data["bottleneck"]) == ("unavailable", None, None, None)
    assert (data["item_time_reason"], data["bottleneck_reason"], data["cost"]["reasons"]) == (
        "no_snapshot", "no_snapshot", ["no_snapshot"])


async def test_an_older_version_without_sections_says_which_is_missing(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json")
    for key in ("item_time", "bottlenecks"):
        payload.pop(key)
    await _finish(db, campaign, payload)
    data = (await client.get(f"{PATH}/{campaign.id}/health")).json()
    assert (data["item_time"], data["bottleneck"]) == (None, None)
    assert (data["item_time_reason"], data["bottleneck_reason"]) == (
        "snapshot_without_item_time", "snapshot_without_bottlenecks")
    assert data["cost"]["reasons"] == ["cost_not_recorded"] and data["cost"]["value_usd"] is None


async def test_a_cost_section_that_does_not_fit_reads_unavailable_never_a_number(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json") | {"cost": {"value_usd": "lots", "coverage": "everything"}}
    await _finish(db, campaign, payload)
    cost = (await client.get(f"{PATH}/{campaign.id}/health")).json()["cost"]
    assert (cost["value_usd"], cost["coverage"], cost["reasons"]) == (None, "unavailable", ["cost_section_invalid"])


async def test_health_passes_verified_unattributed_usage_separately_from_member_cost(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json") | {"cost": {
        "value_usd": 4.25, "coverage": "partial", "members_total": 2, "members_known": 1,
        "unattributed": {"events": 3, "value_usd": 1.25, "reasons": ["native_log_unlisted"]},
    }}
    await _finish(db, campaign, payload)
    response = await client.get(f"{PATH}/{campaign.id}/health")
    assert response.status_code == 200
    cost = response.json()["cost"]
    assert (cost["value_usd"], cost["members_known"]) == (4.25, 1)
    assert cost["unattributed"] == {"events": 3, "value_usd": 1.25, "reasons": ["native_log_unlisted"]}


async def test_an_unknown_campaign_is_404_and_a_bad_id_is_422(client):
    assert (await client.get(f"{PATH}/9999/health")).status_code == 404
    assert (await client.get(f"{PATH}/0/health")).status_code == 422


@pytest.mark.parametrize("frozen", [False, True])
async def test_health_carries_the_snapshots_actor_names(db, world, client, monkeypatch, frozen):
    """#1565 item 11: the Overview names a member actor as the campaign page does, from the snapshot's labels; an older
    version without them reads as none."""
    campaign = await _campaign(db, world)
    snapshot = _snapshot(campaign, actor_labels={"member:57": "V1 GPT-6.2 Astra reviewer"})
    snapshot.item_time = None
    if frozen:
        await _finish(db, campaign, snapshot.model_dump(mode="json"))
    else:
        monkeypatch.setattr(snapshots, "_build", AsyncMock(return_value=snapshot))
    data = (await client.get(f"{PATH}/{campaign.id}/health")).json()
    assert data["actor_labels"] == {"member:57": "V1 GPT-6.2 Astra reviewer"}
    assert (data["item_time"], data["item_time_reason"]) == (None, "snapshot_without_item_time")


async def test_health_of_a_version_without_actor_names_has_none(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json")
    payload.pop("actor_labels", None)
    await _finish(db, campaign, payload)
    assert (await client.get(f"{PATH}/{campaign.id}/health")).json()["actor_labels"] == {}
