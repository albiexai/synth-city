"""Historical reads of the immutable snapshot referenced by a campaign ask."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import factory as factory_api
from app.database import get_db
from app.models.database import CampaignSnapshot
from app.services import campaign_ask_service as asks
from app.services import campaign_finish_service as finish
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams import test_campaign_asks, test_campaign_record
from tests.agent_teams.test_campaign_asks import OPERATOR, T0, _ask
from tests.agent_teams.test_campaign_record import FakeGithub, _issue
from tests.agent_teams.test_campaign_snapshot import _deliver
from tests.auth_clients import gated_app, member
from tests.factory import test_factory_campaign_health
from tests.factory.test_factory_campaign_health import PATH, _snapshot

pytestmark = pytest.mark.asyncio
db = test_campaign_record.db
world = test_campaign_record.world
team = test_campaign_asks.team
fresh_cache = test_factory_campaign_health.fresh_cache


@pytest_asyncio.fixture
async def client(db):
    """A signed-in member. The routes and the test share one session; the sign-in gate has its own engine."""
    async def use_fixture_db():
        yield db

    gate = create_async_engine(db.bind.url)
    with gated_app(async_sessionmaker(gate, expire_on_commit=False)) as gated, \
            patch.dict(gated.dependency_overrides, {get_db: use_fixture_db}):
        async with member(gated, db) as caller:
            yield caller
    await gate.dispose()


def _pin_url(campaign_id, version_id):
    return f"{PATH}/{campaign_id}/snapshot/versions/{version_id}"


def _merged(payload):
    return next(metric["value"] for metric in payload["metrics"] if metric["name"] == "merged")


async def test_pinned_snapshot_stays_at_ask_time_after_a_new_merge(db, team, client, monkeypatch):
    github = FakeGithub(labelled={"a1": [_issue("a1", 1)]})
    monkeypatch.setattr(factory_api, "github_client", github)
    ask = await _ask(db, team, client=github)
    stored = await db.get(CampaignSnapshot, ask.referenced_version_id)
    original = stored.payload
    expected = {
        "snapshot_version_id": ask.referenced_version_id,
        "snapshot_version": ask.referenced_version,
        "calculation_version": ask.calculation_version,
        "cutoff": original["as_of"],
        "snapshot": original,
    }
    assert _merged(original) == 0

    delivered_at = datetime.fromisoformat(original["as_of"]) + timedelta(microseconds=1)
    await _deliver(db, team.world.items[("a1", 1)], delivered_at)
    github.labelled["a1"] = [_issue("a1", 1, state="closed")]
    live = await client.get(f"{PATH}/{team.campaign.id}/snapshot")
    assert live.status_code == 200
    assert _merged(live.json()["snapshot"]) == 1

    rebuild = AsyncMock(side_effect=AssertionError("pinned reads only use stored data"))
    monkeypatch.setattr(snapshots, "build_snapshot", rebuild)
    github_reads = list(github.read)
    await db.commit()
    statements = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement.split()[0])

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        pinned = await client.get(_pin_url(team.campaign.id, ask.referenced_version_id))
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
    assert pinned.status_code == 200
    assert pinned.json() == expected
    assert statements[0] == "BEGIN"
    assert set(statements) == {"BEGIN", "SELECT"}
    assert github.read == github_reads
    rebuild.assert_not_awaited()


@pytest.mark.parametrize(("version", "purpose"), [(0, finish.STAGED), (1, snapshots.FINAL)])
async def test_pinned_snapshot_preserves_staged_and_older_final_payloads(db, team, client, version, purpose):
    original = _snapshot(team.campaign).model_dump(mode="json")
    original.pop("repository_team_wide")
    stored = CampaignSnapshot(campaign_id=team.campaign.id, version=version, purpose=purpose,
                              calculation_version=original["calculation_version"], payload=original,
                              created_by="operator")
    db.add(stored)
    if purpose == snapshots.FINAL:
        team.campaign.status = "finished"
        await db.commit()
        ask = await _ask(db, team)
        assert ask.referenced_version_id == stored.id
    else:
        await db.flush()
        await asks.send_finish_batch(db, team.world.team, stored)
        await db.commit()
    response = await client.get(_pin_url(team.campaign.id, stored.id))
    assert response.status_code == 200
    assert response.json()["snapshot_version"] == version
    assert response.json()["snapshot"] == original


async def test_unknown_unpinned_and_foreign_versions_are_refused(db, team, client):
    ask = await _ask(db, team)
    other = await campaigns.start(db, team.world.other, "label:v4.4", started_at=T0, actor=OPERATOR)
    unpinned = CampaignSnapshot(campaign_id=team.campaign.id, version=1,
                                calculation_version=snapshots.CALCULATION_VERSION,
                                payload=_snapshot(team.campaign).model_dump(mode="json"), created_by="operator")
    db.add(unpinned)
    await db.commit()

    for campaign_id, version_id in (
        (team.campaign.id, unpinned.id + 100),
        (team.campaign.id, unpinned.id),
        (other.id, ask.referenced_version_id),
    ):
        response = await client.get(_pin_url(campaign_id, version_id))
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "campaign_ask_pin_not_found"


@pytest.mark.parametrize("fault", ["missing", "cutoff", "invalid_json", "version", "campaign", "calculation"])
async def test_known_pin_with_unreproducible_snapshot_has_an_explicit_error(db, team, client, fault):
    ask = await _ask(db, team)
    stored = await db.get(CampaignSnapshot, ask.referenced_version_id)
    if fault == "missing":
        await db.delete(stored)
    elif fault == "invalid_json":
        await db.execute(text("UPDATE campaign_snapshots SET payload = 'invalid JSON' WHERE id = :id"),
                         {"id": stored.id})
        db.expire(stored)
    elif fault == "version":
        stored.version -= 1
    elif fault == "campaign":
        stored.payload = stored.payload | {"campaign_id": team.campaign.id + 1}
    elif fault == "calculation":
        stored.payload = stored.payload | {"calculation_version": "different"}
    else:
        stored.payload = {key: value for key, value in stored.payload.items() if key != "as_of"}
    await db.commit()

    response = await client.get(_pin_url(team.campaign.id, ask.referenced_version_id))
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "campaign_ask_snapshot_unavailable"
