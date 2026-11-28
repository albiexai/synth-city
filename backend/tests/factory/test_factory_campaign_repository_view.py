"""#1254 part 1: the per-repository snapshot read behind the campaign page's repository picker."""
import pytest
from sqlalchemy import func, select

from app.api.v1 import factory as factory_api
from app.models.database import Campaign, CampaignSnapshot
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.test_campaign_record import db, world  # noqa: F401  (fixtures)
from tests.agent_teams.test_campaign_snapshot import _campaign, _client  # noqa: F401  (the two-repository campaign)
from tests.factory.test_factory_campaign_health import _snapshot, client, fresh_cache  # noqa: F401  (fixtures and helper)

pytestmark = pytest.mark.asyncio
PATH = "/api/v1/factory/campaigns"
# Team A's campaign: o/a1 has #1 (open) and #2 (merged); o/a2 has #3 (closed without delivery).
TEAM_WIDE = {"cost", "size.mail_messages", "size.mail_by_role", "size.team_size", "size.model_changes",
             "size.member_changes", "metrics.rate_limited_seconds", "friction.rate_limited_time"}


@pytest.fixture(autouse=True)
def github(monkeypatch):
    fake = _client()
    monkeypatch.setattr(factory_api, "github_client", fake)
    return fake


def _counts(data):
    by_name = {m["name"]: m for m in data["snapshot"]["metrics"]}
    return tuple(by_name[name]["value"] for name in ("issues_in_scope", "merged", "closed_without_delivery"))


async def _read(client, campaign, repository=None):
    query = f"?repository={repository}" if repository is not None else ""
    return await client.get(f"{PATH}/{campaign.id}/snapshot{query}")


async def test_each_repository_read_differs_correctly_and_the_campaign_read_is_unchanged(db, world, client):
    campaign = await _campaign(db, world)
    whole = (await _read(client, campaign)).json()
    first = (await _read(client, campaign, "o/a1")).json()
    second = (await _read(client, campaign, "o/a2")).json()
    assert _counts(whole) == (3, 1, 1)
    assert _counts(first) == (2, 1, 0)
    assert _counts(second) == (1, 0, 1)
    assert whole["scope"]["kind"] == "campaign" and whole["scope"]["repository"] is None
    assert (first["scope"]["kind"], first["scope"]["repository"]) == ("repository", "o/a1")
    assert (second["scope"]["kind"], second["scope"]["repository"]) == ("repository", "o/a2")
    # Every section is recalculated for the repository, not only the counts.
    assert [row["repo"] for row in first["snapshot"]["repositories"]] == ["o/a1"]
    assert [row["issues"] for row in first["snapshot"]["repositories"]] == [2]
    assert [row["repo"] for row in whole["snapshot"]["repositories"]] == ["o/a1", "o/a2"]
    assert first["snapshot"]["item_time"]["items"] == 1 and second["snapshot"]["item_time"]["items"] == 0


async def test_the_team_wide_fields_are_unchanged_and_named(db, world, client):
    campaign = await _campaign(db, world)
    whole = (await _read(client, campaign)).json()
    for repository in ("o/a1", "o/a2"):
        data = (await _read(client, campaign, repository)).json()
        assert set(data["scope"]["team_wide"]) == TEAM_WIDE
        assert data["snapshot"]["size"]["team_size"] == whole["snapshot"]["size"]["team_size"]
        assert data["snapshot"]["size"]["mail_messages"] == whole["snapshot"]["size"]["mail_messages"]
        assert data["snapshot"]["size"]["mail_by_role"] == whole["snapshot"]["size"]["mail_by_role"]
        assert data["snapshot"]["size"]["mail_scope"] == "team"
        rate = {m["name"]: m for m in data["snapshot"]["metrics"]}["rate_limited_seconds"]
        assert rate == {m["name"]: m for m in whole["snapshot"]["metrics"]}["rate_limited_seconds"]
    assert whole["scope"]["team_wide"] == []  # nothing is split in the campaign-wide read


async def test_a_repository_in_other_case_reads_the_same_and_is_named_as_the_campaign_names_it(db, world, client):
    campaign = await _campaign(db, world)
    upper = (await _read(client, campaign, "O/A1")).json()  # first, so that this read builds and is not served from the cache
    lower = (await _read(client, campaign, "o/a1")).json()
    assert _counts(upper) == _counts(lower) == (2, 1, 0)
    assert upper["scope"]["repository"] == "o/a1"


async def test_an_unknown_repository_is_404_and_a_malformed_one_is_422(db, world, client):
    campaign = await _campaign(db, world)
    unknown = await _read(client, campaign, "o/zzz")
    assert unknown.status_code == 404 and "repository_not_in_campaign" in unknown.text
    for bad in ("o", "a b/c", "../x/y", "o/a1/extra", "", "o/" + "x" * 300):
        assert (await _read(client, campaign, bad)).status_code == 422, bad


async def test_a_finished_campaign_has_no_repository_view_and_builds_nothing(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    campaign.status = "finished"
    campaign.finished_at = campaign.started_at
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version=snapshots.CALCULATION_VERSION,
                            payload=_snapshot(campaign).model_dump(mode="json"), created_by="operator"))
    await db.commit()
    built = []

    async def builder(*args, **kwargs):
        built.append(1)
        raise AssertionError("a finished campaign is never rebuilt for a repository")

    monkeypatch.setattr(snapshots, "_build", builder)
    data = (await _read(client, campaign, "o/a1")).json()
    assert (data["source"], data["snapshot"], data["reason"]) == ("unavailable", None, "repository_view_not_stored")
    assert data["scope"]["repository"] == "o/a1" and built == []
    assert (await _read(client, campaign)).json()["source"] == "frozen"  # the campaign-wide frozen read still works


async def test_a_repository_read_is_cached_under_its_own_key(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    original, built = snapshots._build, []

    async def counted(*args, **kwargs):
        built.append(1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_build", counted)
    await _read(client, campaign, "o/a1")
    await _read(client, campaign, "o/a1")
    assert len(built) == 1  # a poll within the lifetime is served from the cache
    whole = (await _read(client, campaign)).json()
    assert len(built) == 2 and _counts(whole) == (3, 1, 1)  # the campaign read built its own, with the campaign's numbers
    again = (await _read(client, campaign, "o/a1")).json()
    assert len(built) == 2 and _counts(again) == (2, 1, 0)
    other = (await _read(client, campaign, "o/a2")).json()
    assert len(built) == 3 and _counts(other) == (1, 0, 1)  # another repository has its own entry
    assert snapshots.cached_snapshot(campaign.id).model_dump(mode="json")["repositories"][1]["repo"] == "o/a2"


async def test_the_read_writes_no_row_and_changes_no_campaign(db, world, client):
    campaign = await _campaign(db, world)
    rows = lambda: (db.scalar(select(func.count()).select_from(CampaignSnapshot)), db.scalar(select(func.count()).select_from(Campaign)))  # noqa: E731
    before = [await r for r in rows()]
    for repository in ("o/a1", "o/a2", None):
        assert (await _read(client, campaign, repository)).status_code == 200
    assert [await r for r in rows()] == before
