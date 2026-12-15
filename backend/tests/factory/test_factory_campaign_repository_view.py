"""#1254 part 1: the per-repository snapshot read behind the campaign page's repository picker."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from tests.agent_teams.first_snapshot import freeze_snapshot
from app.api.v1 import factory as factory_api
from app.database import get_db
from app.main import app
from app.models.database import (
    AgentTeamLaunch, Campaign, CampaignSnapshot, FactoryContextKey, GithubRequiredCheckWatch, GithubWorkItem,
)
from app.services import campaign_snapshot_service as snapshots
from tests.agent_teams.test_campaign_record import _issue, db, fresh_world, world  # noqa: F401  (fixtures)
from app.models.database import MailTeamMember
from app.services import factory_audit_service as audit
from tests.agent_teams.test_campaign_snapshot import (  # noqa: F401  (the two-repository campaign and its recorders)
    AS_OF, SYSTEM, T0, _campaign, _ci_campaign, _ci_run, _client, _record_merge_fixture,
)
from tests.agent_teams.test_retro_attempt_collector import _dispatch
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


@asynccontextmanager
async def _client_for(session):
    """An HTTP client of its own on ``session``, as the ``client`` fixture gives each test."""
    async def use_session():
        yield session

    app.dependency_overrides[get_db] = use_session
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)


async def _read(client, campaign, repository=None):
    query = f"?repository={repository}" if repository is not None else ""
    async with asyncio.timeout(10):
        while True:
            response = await client.get(f"{PATH}/{campaign.id}/snapshot{query}")
            if response.status_code != 200 or response.json()["source"] != "building":
                return response
            await asyncio.sleep(0.01)


async def _row_evidence(db, world, github):
    campaign = await _ci_campaign(db, world)
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash="repository-rows")
    db.add(launch)
    await db.flush()
    evidence = (
        ("a1", 10, 30, [(100, 10), (110, 10), (120, 220), (140, 220), (250, 450)]),
        ("a2", 20, 50, [(80, 10)]),
    )
    for repo, first, check_end, merges in evidence:
        github.labelled[repo] = [_issue(repo, number, "closed") for number in range(first, first + len(merges))]
        for number, (merge_seconds, lines) in enumerate(merges, start=first):
            pr, nonce = 100 + number, f"repository-row-{number}"
            item = GithubWorkItem(scope_id=world.scopes[repo], issue_number=number, issue_title="Fixture",
                                  issue_url=f"https://github.com/o/{repo}/issues/{number}", pr_number=pr,
                                  created_at=T0, github_updated_at=T0, dispatch_status="dispatched")
            db.add(item)
            await db.flush()
            await _dispatch(db, item, launch.id, T0, current_nonce=nonce)
            db.add(GithubRequiredCheckWatch(work_item_id=item.id, dispatch_nonce=nonce, scope_revision=0,
                                           pr_number=pr, head_sha="a" * 40, owner_slot_id=1, policy_digest="p",
                                           observed_at=T0, changed_at=T0))
            db.add(_ci_run(world, number, repo=repo, pr=pr, name=f"Check {repo}", queued=10, completed=check_end))
            ended = T0 + timedelta(seconds=merge_seconds)
            artifact = f"o/{repo}/pull/{pr}"
            await _record_merge_fixture(db, item.id, observed_at=ended, fact_time=ended, artifact=artifact,
                                        launch_attempt=audit.launch_attempt_key(item.id, launch.id))
            await audit.record_event(db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=ended,
                                     fact_time=ended, actor=SYSTEM, scope_id=world.scopes[repo],
                                     context_snapshot={"artifact": artifact}, after_values={"additions": lines, "deletions": 0})
    await db.commit()
    return campaign, launch


async def test_the_snapshot_has_attributed_repository_measurements_and_preserves_them_when_frozen(
        db, world, github, client, monkeypatch):
    campaign, _ = await _row_evidence(db, world, github)
    cost = AsyncMock(wraps=snapshots.campaign_cost)
    mail = AsyncMock(wraps=snapshots._mail_by_role)
    collect = AsyncMock(wraps=snapshots.retro_attempt_collector.collect_team_attempts)
    monkeypatch.setattr(snapshots, "campaign_cost", cost)
    monkeypatch.setattr(snapshots, "_mail_by_role", mail)
    monkeypatch.setattr(snapshots.retro_attempt_collector, "collect_team_attempts", collect)
    response = await _read(client, campaign)
    assert response.status_code == 200, response.text
    snapshot = response.json()["snapshot"]
    first, second = snapshot["repositories"]
    assert (first["repo"], second["repo"]) == ("o/a1", "o/a2")
    for row, n, seconds, share in ((first, 5, 120, 100 / 720), (second, 1, 80, 40 / 80)):
        for field, value in (("issue_count", n), ("merged", n), ("item_time", seconds), ("ci_share", share)):
            metric = row[field]
            assert metric["value"] == pytest.approx(value)
            assert (metric["sample_count"], metric["coverage"]) == (n, "full")
        assert {"cost", "mail_messages", "mail_by_role"}.isdisjoint(row)
    first_top, second_top = first["top_bottleneck"], second["top_bottleneck"]
    assert (first_top["state"], first_top["sample_count"], first_top["coverage"]) == ("ranked", 5, "full")
    assert first_top["stage"]["actor"] == "o/a1[github-actions]:Check a1"
    assert (second_top["state"], second_top["sample_count"], second_top["coverage"]) == ("below_thresholds", 1, "full")
    assert second_top["stage"] is None
    assert snapshot["repository_team_wide"] == ["cost", "size.mail_messages", "size.mail_by_role"]
    assert snapshot["size"]["mail_scope"] == "team"
    assert cost.await_count == mail.await_count == collect.await_count == 1 and github.read == ["a1", "a2"]
    selected = (await _read(client, campaign, "O/A1")).json()["snapshot"]["repositories"]
    assert selected == [first]

    await freeze_snapshot(db, campaign, github, actor=SYSTEM, as_of=datetime.fromisoformat(snapshot["as_of"]))
    campaign.status = "finished"
    campaign.finished_at = AS_OF
    await db.commit()
    frozen = (await _read(client, campaign)).json()
    assert frozen["source"] == "frozen"
    assert frozen["snapshot"]["repositories"] == [first, second]
    assert frozen["snapshot"]["repository_team_wide"] == snapshot["repository_team_wide"]


async def test_repository_rows_keep_partial_timing_and_bottleneck_evidence_local(
        db, world, github, client, monkeypatch):
    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 0)
    campaign, launch = await _row_evidence(db, world, github)
    # One more observed attempt contributes no time to the leading stage. The
    # source recorded its merge but supplied no timestamp.
    github.labelled["a1"].extend(_issue("a1", number, "closed") for number in (15, 16))
    untimed = GithubWorkItem(scope_id=world.scopes["a1"], issue_number=15, issue_title="Untimed merge",
                             issue_url="https://github.com/o/a1/issues/15", pr_number=115,
                             created_at=T0, github_updated_at=T0, dispatch_status="dispatched")
    db.add(untimed)
    await db.flush()
    await _dispatch(db, untimed, launch.id, T0, current_nonce="repository-row-15")
    await _record_merge_fixture(db, untimed.id, observed_at=T0 + timedelta(seconds=150), fact_time=None,
                                artifact="o/a1/pull/115", launch_attempt=audit.launch_attempt_key(untimed.id, launch.id))
    await db.commit()

    response = await _read(client, campaign)
    assert response.status_code == 200, response.text
    first, second = response.json()["snapshot"]["repositories"]
    timing = first["item_time"]
    assert (timing["value"], timing["sample_count"], timing["unknown_count"], timing["coverage"]) == (
        120, 5, 1, "partial")
    assert timing["unknown_reasons"] == ["delivery_history_missing", "merge_time_not_recorded"]
    top = first["top_bottleneck"]
    assert (top["state"], top["sample_count"], top["coverage"]) == ("ranked", 5, "partial")
    assert top["stage"]["items"] == top["sample_count"]
    assert top["stage"]["actor"] == "o/a1[github-actions]:Check a1"
    assert "no_attempt_recorded" in top["unknown_reasons"]
    scoped = (await _read(client, campaign, "o/a1")).json()["snapshot"]
    assert scoped["bottlenecks"]["whole_campaign"]["items"] == 6
    assert scoped["repositories"] == [first]

    for field, value in (("issue_count", 1), ("merged", 1), ("item_time", 80), ("ci_share", 0.5)):
        metric = second[field]
        assert (metric["value"], metric["sample_count"], metric["coverage"], metric["unknown_reasons"]) == (
            value, 1, "full", [])
    top = second["top_bottleneck"]
    assert (top["state"], top["sample_count"], top["coverage"], top["unknown_reasons"]) == (
        "below_thresholds", 1, "full", [])


async def test_repository_rows_keep_unavailable_evidence_unknown(db, world, github, client):
    campaign = await _campaign(db, world)
    github.broken.add("a2")
    first, second = (await _read(client, campaign)).json()["snapshot"]["repositories"]
    assert first["issue_count"]["value"] == 2 and first["issue_count"]["coverage"] == "full"
    assert first["merged"]["value"] == 1 and first["merged"]["sample_count"] == 2
    assert first["item_time"]["value"] is None and first["ci_share"]["value"] is None
    assert first["item_time"]["unknown_reasons"] and first["ci_share"]["unknown_reasons"]
    assert second["issues"] is None and second["reason"] == "github_unreadable"
    for field in ("issue_count", "merged", "item_time", "ci_share"):
        assert second[field]["value"] is None and second[field]["coverage"] == "unavailable"
        assert second[field]["unknown_reasons"] == ["github_unreadable"]
    assert second["top_bottleneck"]["state"] == "unknown" and second["top_bottleneck"]["stage"] is None
    assert second["top_bottleneck"]["unknown_reasons"] == ["github_unreadable"]
    github.broken.clear()
    snapshots.clear_cache()
    second = (await _read(client, campaign)).json()["snapshot"]["repositories"][1]
    assert second["merged"]["value"] == 0 and second["merged"]["coverage"] == "full"
    assert second["item_time"]["value"] is None and second["ci_share"]["value"] is None


async def test_each_repository_read_differs_correctly_and_the_campaign_read_is_unchanged(db, world, client):
    campaign = await _campaign(db, world)
    whole = (await _read(client, campaign)).json()
    first = (await _read(client, campaign, "o/a1")).json()
    second = (await _read(client, campaign, "o/a2")).json()
    assert _counts(whole) == (2, 1, 1)
    assert _counts(first) == (2, 1, 0)
    assert _counts(second) == (0, 0, 1)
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
    assert len(built) == 2 and _counts(whole) == (2, 1, 1)  # the campaign read built its own, with the campaign's numbers
    again = (await _read(client, campaign, "o/a1")).json()
    assert len(built) == 2 and _counts(again) == (2, 1, 0)
    other = (await _read(client, campaign, "o/a2")).json()
    assert len(built) == 3 and _counts(other) == (0, 0, 1)  # another repository has its own entry
    assert snapshots.cached_snapshot(campaign.id).model_dump(mode="json")["repositories"][1]["repo"] == "o/a2"


async def test_the_read_writes_no_row_and_changes_no_campaign(db, world, client):
    campaign = await _campaign(db, world)
    rows = lambda: (db.scalar(select(func.count()).select_from(CampaignSnapshot)), db.scalar(select(func.count()).select_from(Campaign)))  # noqa: E731
    before = [await r for r in rows()]
    for repository in ("o/a1", "o/a2", None):
        assert (await _read(client, campaign, repository)).status_code == 200
    assert [await r for r in rows()] == before


# Review 531: evidence that another repository recorded must not make this repository's covered figure unknown.
async def _view(db, campaign, repository):
    return await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False, repository=repository)


async def test_a_check_run_without_a_pull_request_of_the_other_repository_leaves_this_repository_known(db, world):
    campaign = await _ci_campaign(db, world)
    db.add(_ci_run(world, 1, repo="a1", pr=101))
    await db.commit()
    before = {r: (await _view(db, campaign, r)).ci.observed_checks for r in ("o/a1", "o/a2")}
    whole_before = (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)).ci.observed_checks
    db.add(_ci_run(world, 9, repo="a2", pr=None))  # recorded by o/a2, with no pull request number
    await db.commit()
    first, second = (await _view(db, campaign, "o/a1")).ci.observed_checks, (await _view(db, campaign, "o/a2")).ci.observed_checks
    assert first == before["o/a1"] and first.coverage == "full" and first.value == 1
    assert second.unknown_count == 1 and second.coverage != "full"  # its own repository: the uncertainty stays
    whole = (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)).ci.observed_checks
    assert whole.unknown_count == whole_before.unknown_count + 1  # the campaign-wide control keeps it too


async def _member_error(db, world, repo):
    db.add(MailTeamMember(id=61, identity_key="fixture-61", repo_id=repo, repo_path="/r", repo_name=repo,
                          display_name="Member 61"))
    await db.flush()
    await audit.record_event(db, event_kind="owner_status_report", source="test", occurred_at=T0, scope_id=world.scopes[repo],
                             actor=audit.derive_actor(actor_kind="member", member_id=61), action_outcome="rejected")
    await db.commit()


async def test_a_member_error_without_an_issue_of_the_other_repository_leaves_this_repository_known(db, world):
    campaign = await _ci_campaign(db, world)
    before = (await _view(db, campaign, "o/a1")).friction.agent_errors
    assert before.coverage == "full" and before.value == 0
    await _member_error(db, world, "a2")  # a scope-bound error of o/a2 with no issue number
    assert (await _view(db, campaign, "o/a1")).friction.agent_errors == before
    own = (await _view(db, campaign, "o/a2")).friction.agent_errors
    assert own.unknown_count == 1 and own.value is None  # its own repository: unknown stays


async def _unplaced_delivery(db, world, repo):
    await audit.record_event(
        db, event_kind="delivery_evidence", source="test", occurred_at=T0, fact_time=T0, fact_source="github_pull_request_merged",
        actor=SYSTEM, scope_id=world.scopes[repo], action_outcome="applied", delivery_outcome="delivered",
        completion_kind="merged_code", context_snapshot={"artifact": f"o/{repo}/pull/77"})
    await db.commit()


async def test_a_delivery_without_an_issue_of_the_other_repository_leaves_this_repository_known(db, world):
    campaign = await _ci_campaign(db, world)
    before = {m.name: m for m in (await _view(db, campaign, "o/a2")).metrics}["closed_without_delivery"]
    assert before.value == 1 and before.coverage == "full"
    await _unplaced_delivery(db, world, "a1")  # a scope-bound delivery of o/a1 that no issue number places
    after = {m.name: m for m in (await _view(db, campaign, "o/a2")).metrics}["closed_without_delivery"]
    assert after == before


async def test_a_delivery_without_an_issue_of_this_repository_keeps_this_repository_unknown(db, world):
    campaign = await _ci_campaign(db, world)
    await _unplaced_delivery(db, world, "a2")
    own = {m.name: m for m in (await _view(db, campaign, "o/a2")).metrics}["closed_without_delivery"]
    assert own.coverage != "full" and own.unknown_count == 1  # the closed issue may be that delivery's: unknown stays
    whole = {m.name: m for m in (await snapshots.build_snapshot(db, campaign, _client(), as_of=AS_OF, cached=False)).metrics}
    assert whole["closed_without_delivery"].coverage != "full" and whole["closed_without_delivery"].unknown_count == 1


# Review 531: a repository that a complete frozen snapshot excludes is refused.
async def _freeze(db, campaign, repositories):
    campaign.status = "finished"
    campaign.finished_at = campaign.started_at
    payload = _snapshot(campaign).model_dump(mode="json", exclude_unset=True)
    payload["repositories"] = [row.model_dump(mode="json", exclude_unset=True) for row in repositories]
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version=snapshots.CALCULATION_VERSION,
                            payload=payload, created_by="operator"))
    await db.commit()


def _repo(name, complete=True):
    return snapshots.SnapshotRepository(repo=name, issues=1 if complete else None, complete=complete,
                                        reason=None if complete else "incomplete_read")


async def test_a_repository_that_a_complete_frozen_snapshot_excludes_is_404_and_a_known_one_is_unavailable(db, world, client):
    campaign = await _campaign(db, world)
    await _freeze(db, campaign, [_repo("o/a1"), _repo("o/a2")])
    known = await _read(client, campaign, "O/A1")
    assert known.status_code == 200 and known.json()["reason"] == "repository_view_not_stored"
    absent = await _read(client, campaign, "o/zzz")
    assert absent.status_code == 404 and "repository_not_in_campaign" in absent.text
    legacy = (await _read(client, campaign)).json()["snapshot"]
    assert legacy["repository_team_wide"] == []
    assert legacy["repositories"][0]["issues"] == 1
    assert all(legacy["repositories"][0][key] is None
               for key in ("issue_count", "merged", "item_time", "ci_share", "top_bottleneck"))


@pytest.mark.parametrize("listed", [[], [_repo("o/a1"), _repo("o/a2", complete=False)]])
async def test_a_frozen_snapshot_that_cannot_show_the_full_set_never_refuses_a_name(db, world, client, listed):
    campaign = await _campaign(db, world)
    await _freeze(db, campaign, listed)
    data = (await _read(client, campaign, "o/zzz")).json()  # an unknown name stays unavailable: the set is not established
    assert (data["source"], data["snapshot"], data["reason"]) == ("unavailable", None, "repository_view_not_stored")


# Review 534: a retired scope key never gives its evidence to the repository that now holds its numeric id.
async def _retire_and_reuse(db, world, repo, reused_by):
    """The scope's lifetime ends and its numeric id is reused by another repository's scope."""
    key = (await db.execute(select(FactoryContextKey).where(
        FactoryContextKey.key_kind == "scope", FactoryContextKey.numeric_id == world.scopes[repo],
        FactoryContextKey.retired_at.is_(None)))).scalar_one()
    key.retired_at = AS_OF
    key.numeric_id = world.scopes[reused_by]  # the numeric id now names the other repository's scope
    await db.commit()


async def test_a_member_error_of_a_retired_scope_stays_unknown_in_every_repository_view(db, world):
    campaign = await _ci_campaign(db, world)
    db.add(MailTeamMember(id=61, identity_key="fixture-61", repo_id="a1", repo_path="/r", repo_name="a1", display_name="Member 61"))
    await db.flush()
    # An error under a retired scope key, with no repository name. The numeric id of that key is now o/a1's scope.
    await audit.record_event(db, event_kind="owner_status_report", source="test", occurred_at=T0,
                             actor=audit.derive_actor(actor_kind="member", member_id=61), action_outcome="rejected",
                             team_context_key=campaign.team_context_key, scope_context_key="scope:retired")
    db.add(FactoryContextKey(key_kind="scope", numeric_id=world.scopes["a1"], context_key="scope:retired", retired_at=AS_OF))
    await db.commit()
    for repository in ("o/a1", "o/a2"):
        errors = (await _view(db, campaign, repository)).friction.agent_errors
        assert errors.unknown_count == 1 and errors.coverage != "full", repository  # never a covered zero


async def test_a_delivery_of_a_retired_scope_stays_unknown_in_every_repository_view(db, world):
    campaign = await _ci_campaign(db, world)
    # A merged delivery under a retired scope key, with no repository name and no issue. That key's numeric id is now o/a1's.
    await audit.record_event(
        db, event_kind="delivery_evidence", source="test", occurred_at=T0, fact_time=T0, fact_source="github_pull_request_merged",
        actor=SYSTEM, action_outcome="applied", delivery_outcome="delivered", completion_kind="merged_code",
        team_context_key=campaign.team_context_key, scope_context_key="scope:retired", context_snapshot={"artifact": "pr:77"})
    db.add(FactoryContextKey(key_kind="scope", numeric_id=world.scopes["a1"], context_key="scope:retired", retired_at=AS_OF))
    await db.commit()
    closed = {m.name: m for m in (await _view(db, campaign, "o/a2")).metrics}["closed_without_delivery"]
    assert closed.coverage != "full" and closed.unknown_count == 1  # the retired scope's repository is not established


# Review 534: frozen evidence is validated before it is read as exhaustive.
async def _freeze_payload(db, campaign, payload):
    campaign.status = "finished"
    campaign.finished_at = campaign.started_at
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version=snapshots.CALCULATION_VERSION,
                            payload=payload, created_by="operator"))
    await db.commit()


async def test_a_frozen_snapshot_of_another_campaign_never_refuses_a_name(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_copy(update={"campaign_id": campaign.id + 1000,
                                                     "repositories": [_repo("o/a1"), _repo("o/a2")]}).model_dump(mode="json")
    await _freeze_payload(db, campaign, payload)
    data = (await _read(client, campaign, "o/zzz")).json()
    assert (data["source"], data["reason"]) == ("unavailable", "repository_view_not_stored")


async def test_a_frozen_row_without_a_usable_repository_name_never_refuses_a_name(db, world, client):
    campaign = await _campaign(db, world)
    payload = _snapshot(campaign).model_dump(mode="json")
    payload["repositories"] = [{"issues": 1, "complete": True}, {"repo": "o/a2", "issues": 1, "complete": True}]  # one has no name
    await _freeze_payload(db, campaign, payload)
    assert (await _read(client, campaign, "o/zzz")).json()["reason"] == "repository_view_not_stored"


async def test_a_frozen_row_with_an_empty_repository_name_never_refuses_a_name(db, world, client):
    campaign = await _campaign(db, world)
    await _freeze(db, campaign, [_repo(" "), _repo("o/a2")])
    assert (await _read(client, campaign, "o/zzz")).json()["reason"] == "repository_view_not_stored"


# Names that fail the owner/name pattern, and the one name that fails only the length limit.
MALFORMED_NAMES = {
    "pattern": ["o", "o/a/2", "o/", "/a2", "o/a 2"],
    "length": ["o/" + "x" * 300],
}


@pytest.mark.parametrize("group", list(MALFORMED_NAMES))
async def test_a_frozen_list_with_a_malformed_repository_name_never_refuses_a_name(tmp_path, monkeypatch, group):
    # Scenario: every name of the group, each on its own database, GitHub fake and client (was 6 parametrized cases).
    case = _case_a_frozen_list_with_a_malformed_repository_name_never_refuses_a_name
    for n, name in enumerate(MALFORMED_NAMES[group]):
        async with fresh_world(tmp_path, f"v{n}") as (db, world):
            with monkeypatch.context() as mp:
                mp.setattr(factory_api, "github_client", _client())
                async with _client_for(db) as client:
                    try:
                        await case(db, world, client, name)
                    except Exception as error:  # any failure, including a 404 read whose body has no "source"
                        error.add_note(f"case: {case.__name__}, group: {group}, name: {name!r}")
                        raise


async def _case_a_frozen_list_with_a_malformed_repository_name_never_refuses_a_name(db, world, client, name):
    campaign = await _campaign(db, world)
    await _freeze(db, campaign, [_repo("o/a1"), _repo(name)])  # complete rows, but one is not an owner/name identity
    data = (await _read(client, campaign, "o/a2")).json()
    assert (data["source"], data["reason"]) == ("unavailable", "repository_view_not_stored")


async def test_a_valid_exhaustive_frozen_list_still_refuses_an_absent_name(db, world, client):
    campaign = await _campaign(db, world)
    await _freeze(db, campaign, [_repo("o/a1"), _repo("o/a2")])
    assert (await _read(client, campaign, "o/a3")).status_code == 404
