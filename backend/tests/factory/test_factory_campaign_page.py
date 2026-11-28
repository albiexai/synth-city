"""#1253 piece 1: the read-only snapshot route behind the live campaign page."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError

from app.api.v1 import factory as factory_api
from app.models.database import Campaign, CampaignSnapshot, FactoryContextKey
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.test_campaign_record import db, world  # noqa: F401  (fixtures)
from tests.factory.test_factory_campaign_health import (  # noqa: F401  (fixtures and helpers)
    CUTOFF, START, _campaign, _finish, _snapshot, client, fresh_cache,
)

pytestmark = pytest.mark.asyncio
PATH = "/api/v1/factory/campaigns"
LATER_SECTIONS = ("time_went", "flow", "size", "ci", "friction")


def _s(name, value):
    return snapshots._sample(name, "count", value, 3, source="test")


def _recorded(campaign):
    """A snapshot with the sections that #1247 added: CI and friction."""
    ci = snapshots.CiSection(
        observed_checks=_s("observed_checks", 5), required_checks=[], non_required_checks=[], check_outcomes=[],
        slowest_required_check=None, item_time_share=_s("ci_item_time_share", 0.2),
        queue_under_load=snapshots.QueueLoadSection(quiet_queue_seconds=_s("quiet", 30), loaded_queue_seconds=_s("loaded", 90)))
    friction = snapshots.FrictionSection(
        hand_merges=_s("hand_merges", 2), outside_merges=[snapshots.OutsideMerge(artifact="o/a1#1", merged_by="x", merged_by_type="User")],
        decision_waits=_s("decision_waits", 23), decision_wait_seconds=_s("decision_wait_seconds", 24480),
        rate_limited_time=_s("rate_limited_seconds", 0), agent_errors=_s("agent_errors", 1))
    return _snapshot(campaign, ci=ci, friction=friction)


async def _rows(db):
    return (await db.scalar(select(func.count()).select_from(CampaignSnapshot)),
            await db.scalar(select(func.count()).select_from(Campaign)))


async def test_a_live_campaign_returns_its_header_and_the_full_snapshot(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    monkeypatch.setattr(snapshots, "_build", AsyncMock(return_value=_recorded(campaign)))
    result = await client.get(f"{PATH}/{campaign.id}/snapshot")
    assert result.status_code == 200
    data = result.json()
    assert (data["schema_version"], data["source"], data["frozen_at"], data["reason"]) == (1, "live", None, None)
    assert data["campaign"] == {
        "id": campaign.id, "selector": "label:v4.4", "status": "active", "started_at": START.isoformat(),
        "finished_at": None, "team": {"id": world.team, "name": "A"}}
    snapshot = data["snapshot"]
    assert (snapshot["campaign_id"], snapshot["as_of"]) == (campaign.id, CUTOFF.isoformat())
    assert snapshot["item_time"]["bands"][0]["median_seconds"] == 2280.0
    assert snapshot["bottlenecks"]["last_four_hours"]["label"] == "Last 4 hours"


async def test_the_ci_and_friction_sections_are_present_when_recorded_and_null_when_not(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    builder = AsyncMock(return_value=_recorded(campaign))
    monkeypatch.setattr(snapshots, "_build", builder)
    snapshot = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["snapshot"]
    assert snapshot["friction"]["hand_merges"]["value"] == 2 and snapshot["friction"]["decision_waits"]["value"] == 23
    assert snapshot["ci"]["observed_checks"]["value"] == 5
    snapshots.clear_cache()
    builder.return_value = _snapshot(campaign)
    snapshot = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["snapshot"]
    assert snapshot["ci"] is None and snapshot["friction"] is None  # absent, never an empty or zero section


async def test_a_finished_campaign_returns_its_stored_version_and_builds_nothing(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, _recorded(campaign).model_dump(mode="json"))
    builder = AsyncMock(side_effect=AssertionError("a frozen read builds nothing"))
    monkeypatch.setattr(snapshots, "_build", builder)
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert (data["source"], data["reason"], builder.await_count) == ("frozen", None, 0)
    assert data["campaign"]["status"] == "finished" and data["campaign"]["finished_at"] == CUTOFF.isoformat()
    assert data["frozen_at"] is not None and data["snapshot"]["friction"]["hand_merges"]["value"] == 2


async def test_a_finished_campaign_without_a_snapshot_is_unavailable_with_a_reason(db, world, client):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, None)
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert (data["source"], data["snapshot"], data["frozen_at"], data["reason"]) == ("unavailable", None, None, "no_snapshot")
    assert data["campaign"]["id"] == campaign.id  # the header still reads


async def test_a_stored_payload_that_cannot_be_read_is_unavailable_never_a_partial_page(db, world, client):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, {"campaign_id": campaign.id, "metrics": "not a list"})
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert (data["source"], data["snapshot"], data["reason"]) == ("unavailable", None, "snapshot_invalid")


async def test_a_stored_version_of_another_campaign_is_unavailable_and_keeps_the_requested_header(db, world, client):
    campaign = await _campaign(db, world)
    other = _snapshot(campaign).model_dump(mode="json") | {"campaign_id": campaign.id + 1000}
    await _finish(db, campaign, other)
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert (data["source"], data["snapshot"], data["frozen_at"], data["reason"]) == ("unavailable", None, None, "snapshot_invalid")
    assert data["campaign"]["id"] == campaign.id and data["campaign"]["status"] == "finished"


async def test_a_stored_value_that_is_not_json_is_unavailable_with_the_header_and_builds_nothing(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, _snapshot(campaign).model_dump(mode="json"))
    await db.execute(text("UPDATE campaign_snapshots SET payload = '{not json' WHERE campaign_id = :id"), {"id": campaign.id})
    await db.commit()
    builder = AsyncMock(side_effect=AssertionError("a frozen read builds nothing"))
    monkeypatch.setattr(snapshots, "_build", builder)
    result = await client.get(f"{PATH}/{campaign.id}/snapshot")
    assert result.status_code == 200 and builder.await_count == 0
    data = result.json()
    assert (data["source"], data["snapshot"], data["reason"]) == ("unavailable", None, "snapshot_invalid")
    assert data["campaign"]["id"] == campaign.id and data["campaign"]["selector"] == "label:v4.4"


async def test_a_genuine_database_error_is_not_hidden_as_an_unreadable_version(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    await _finish(db, campaign, None)

    async def broken(db, campaign_id):
        raise OperationalError("SELECT", {}, Exception("disk I/O error"))

    monkeypatch.setattr(snapshots, "latest", broken)
    result = await client.get(f"{PATH}/{campaign.id}/snapshot")
    assert result.status_code == 500 and "snapshot_invalid" not in result.text  # an error stays an error


async def test_an_older_stored_version_reads_back_with_the_later_sections_null(db, world, client):
    campaign = await _campaign(db, world)
    payload = _recorded(campaign).model_dump(mode="json")
    for key in LATER_SECTIONS:
        payload.pop(key)
    await _finish(db, campaign, payload)
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert data["source"] == "frozen" and data["reason"] is None
    assert [data["snapshot"][key] for key in LATER_SECTIONS] == [None] * len(LATER_SECTIONS)
    assert data["snapshot"]["item_time"]["timed"] == 4


async def test_a_retired_team_has_no_name_in_the_header(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    monkeypatch.setattr(snapshots, "_build", AsyncMock(return_value=_snapshot(campaign)))
    await db.execute(update(FactoryContextKey).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == world.team).values(
        retired_at=START + timedelta(days=1)))
    await db.commit()
    assert (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["campaign"]["team"] is None


async def test_the_route_writes_no_row_and_makes_no_github_call(db, world, client, monkeypatch):
    live = await _campaign(db, world)
    monkeypatch.setattr(snapshots, "_build", AsyncMock(return_value=_snapshot(live)))
    spy = MagicMock()
    monkeypatch.setattr(factory_api, "github_client", spy)
    before = await _rows(db)
    assert (await client.get(f"{PATH}/{live.id}/snapshot")).status_code == 200
    await _finish(db, live, _snapshot(live).model_dump(mode="json"))
    after_finish = await _rows(db)
    assert (await client.get(f"{PATH}/{live.id}/snapshot")).status_code == 200
    assert await _rows(db) == after_finish and after_finish[0] == before[0] + 1  # only the test's own stored version
    assert spy.method_calls == [] and spy.mock_calls == []


async def test_an_unknown_campaign_is_404_and_a_bad_id_is_422(client):
    assert (await client.get(f"{PATH}/9999/snapshot")).status_code == 404
    assert (await client.get(f"{PATH}/0/snapshot")).status_code == 422
    assert (await client.get(f"{PATH}/{2**63}/snapshot")).status_code == 422
