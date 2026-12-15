"""#1253 piece 1: the read-only snapshot route behind the live campaign page."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError

from tests.agent_teams.first_snapshot import freeze_snapshot
from app.api.v1 import campaigns as campaigns_api
from app.api.v1 import factory as factory_api
from app.config import settings
from app.models.database import (
    AgentTeamLaunch, Campaign, CampaignSnapshot, FactoryContextKey, GithubHeadReview, GithubWorkItem, TeamGithubScope,
)
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.github_client import GithubClientResponseError, GithubCommitSnapshot, GithubPullFile, GithubTreeEntry
from app.services.github_pr_size import PullLineSize
from app.services.retro_attempt_collector import TeamAttempts
from tests.agent_teams.test_campaign_record import FakeGithub, _issue, _stopped
from tests.agent_teams.test_campaign_record import db as db
from tests.agent_teams.test_campaign_record import world as world
from tests.agent_teams.test_campaign_snapshot import _deliver, _record_merge_fixture
from tests.agent_teams.test_retro_attempt_collector import _dispatch
from tests.factory.test_factory_campaign_health import CUTOFF, START, _campaign, _finish, _snapshot
from tests.factory.test_factory_campaign_health import client as client
from tests.factory.test_factory_campaign_health import fresh_cache as fresh_cache

pytestmark = pytest.mark.asyncio
PATH = "/api/v1/factory/campaigns"
RECOMPUTE = "/api/v1/agent-teams/campaigns"
OPERATOR_KEY = "synthetic-recompute-key"
LATER_SECTIONS = ("time_went", "flow", "size", "ci", "friction", "lessons")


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


@pytest.mark.parametrize(("outcome", "ready"), [
    ("closed", True), ("merged", True), ("deferred", True), ("superseded", True),
    ("open", False), ("empty", False), ("unreadable", None),
])
async def test_finish_prompt_uses_the_campaign_membership_and_disposition(db, world, client, monkeypatch, outcome, ready):
    campaign = await _campaign(db, world)
    issue = _issue("a1", 1, state="closed" if outcome in {"closed", "unreadable"} else "open")
    labelled = {"a1": [] if outcome == "empty" else [issue], "a2": []}
    if outcome == "open":
        labelled["a1"].append(_issue("a1", 2, state="closed"))
    github = FakeGithub(labelled=labelled, broken=["a2"] if outcome == "unreadable" else [])
    monkeypatch.setattr(factory_api, "github_client", github)
    at = START + timedelta(hours=1)
    item_id = world.items[("a1", 1)]
    if outcome == "merged":
        await _deliver(db, item_id, at)
    elif outcome in {"deferred", "superseded"}:
        await _stopped(db, item_id, outcome, at, target_milestone="Next release", superseding_pr_number=77)

    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert data["ready_to_finish"] is ready
    assert github.read == ["a1", "a2"]  # the prompt uses the snapshot's observation


async def test_live_prompt_does_not_reuse_a_historical_snapshot_without_readiness(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    github = FakeGithub(labelled={"a1": [_issue("a1", 1, "closed")]})
    monkeypatch.setattr(factory_api, "github_client", github)
    historical = await snapshots.build_snapshot(db, campaign, github, as_of=datetime.now(UTC))
    assert historical.ready_to_finish is None
    assert (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["ready_to_finish"] is True


async def test_a_finished_repository_cannot_trigger_the_campaign_finish_prompt(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    github = FakeGithub(labelled={"a1": [_issue("a1", 1, "closed")], "a2": [_issue("a2", 3)]})
    monkeypatch.setattr(factory_api, "github_client", github)
    url = f"{PATH}/{campaign.id}/snapshot"
    filtered = (await client.get(url, params={"repository": "o/a1"})).json()
    assert filtered["scope"]["repository"] == "o/a1"
    assert filtered["ready_to_finish"] is None
    assert (await client.get(url)).json()["ready_to_finish"] is False


async def test_finishing_and_frozen_campaigns_do_not_prompt(db, world, client, monkeypatch):
    campaign = await _campaign(db, world)
    monkeypatch.setattr(factory_api, "github_client", FakeGithub(labelled={"a1": [_issue("a1", 1, "closed")]}))
    campaign.status = "finishing"
    await db.commit()
    assert (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["ready_to_finish"] is None
    await _finish(db, campaign, _snapshot(campaign).model_dump(mode="json"))
    assert (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()["ready_to_finish"] is None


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
    assert data["snapshot_version"] == 1


@pytest.mark.parametrize("key", [None, "wrong-key"])
async def test_recompute_requires_the_director_key(db, world, client, monkeypatch, key):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    await _finish(db, campaign, _snapshot(campaign).model_dump(mode="json"))
    headers = {"X-Synth-City-Operator-Token": key} if key is not None else {}
    refused = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute", headers=headers)
    assert refused.status_code == 401
    assert (await _rows(db))[0] == 1


async def test_recompute_rejects_an_active_campaign(db, world, client, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    refused = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                                headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert refused.status_code == 409
    assert refused.json()["detail"] == "campaign_snapshot_not_frozen"
    assert (await _rows(db))[0] == 0


async def test_recompute_appends_a_version_and_keeps_the_frozen_lessons(db, world, client, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    lessons = snapshots.CampaignLessons(changes=[], change_coverage="full", timing_coverage="unavailable",
                                        timing_unknown_reasons=[], unacted_suggestions=[], views=[])
    original = _snapshot(campaign, lessons=lessons).model_dump(mode="json")
    await _finish(db, campaign, original)
    monkeypatch.setattr(snapshots, "_build", AsyncMock(return_value=_recorded(campaign)))
    result = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                               headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert result.status_code == 204
    versions = (await db.scalars(select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign.id)
                                .order_by(CampaignSnapshot.version))).all()
    assert [version.version for version in versions] == [1, 2]
    assert versions[0].payload == original
    assert versions[1].payload["lessons"] == original["lessons"]
    body = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert body["snapshot_version"] == 2 and body["snapshot"]["lessons"] == original["lessons"]


@pytest.mark.parametrize("prior_recompute", [False, True])
async def test_recompute_uses_version_ones_cutoff_after_finish(db, world, client, monkeypatch, prior_recompute):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    github = FakeGithub(labelled={"a1": [_issue("a1", 1, "closed"), _issue("a1", 2)]})
    monkeypatch.setattr(campaigns_api, "github_client", github)
    await _deliver(db, world.items[("a1", 1)], CUTOFF - timedelta(hours=1))
    actor = {"actor_kind": "operator"}
    first = await freeze_snapshot(db, campaign, github, actor=actor, as_of=CUTOFF)
    assert first.item_time.items == 1
    original = first.model_dump(mode="json")

    await _deliver(db, world.items[("a1", 2)], CUTOFF + timedelta(hours=1))
    github.labelled["a1"][1] = _issue("a1", 2, "closed")
    campaign.status = "finished"
    campaign.finished_at = CUTOFF + timedelta(hours=2)
    await db.commit()
    if prior_recompute:
        wider = await snapshots.recompute(db, campaign, github, actor=actor, as_of=campaign.finished_at)
        assert wider.as_of == campaign.finished_at and wider.item_time.items == 2

    result = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                               headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert result.status_code == 204, result.text
    body = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert body["snapshot_version"] == (3 if prior_recompute else 2)
    assert body["snapshot"]["item_time"]["items"] == first.item_time.items
    assert body["snapshot"]["as_of"] == original["as_of"]
    in_scope = next(metric for metric in body["snapshot"]["metrics"] if metric["name"] == "issues_in_scope")
    assert in_scope["value"] is None and "membership_read_after_cutoff" in in_scope["unknown_reasons"]
    assert (await snapshots._first(db, campaign.id)).payload == original


@pytest.mark.parametrize("historical_read", ["matching", "unfiltered", "different_merge_time"])
async def test_recompute_uses_excluded_lines_in_size_and_item_time_for_v44(db, world, client, monkeypatch, historical_read):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await campaigns.start(db, world.team, "milestone:v4.4", started_at=START,
                                     actor={"actor_kind": "operator"})
    original = _snapshot(campaign).model_dump(mode="json")
    merged_at = CUTOFF - timedelta(hours=1)
    head, tree, root_attrs, nested_attrs = (digit * 40 for digit in "abcd")
    scope = await db.get(TeamGithubScope, world.scopes["a1"])
    scope.size_exclusion_globs = ["subprojects/**"]
    cases = {
        42: [GithubPullFile("app/main.c", 30), GithubPullFile("frontend/package-lock.json", 2000)],
        43: [GithubPullFile("src/generated.c", 45), GithubPullFile("src/keep.c", 11),
             GithubPullFile("dependencies/external.c", 70), GithubPullFile("subprojects/demo/local.c", 44)],
    }
    for (repo, issue), number, at in [
        (("a1", 1), 42, merged_at), (("a1", 2), 43, merged_at),
        (("a2", 3), 44, CUTOFF + timedelta(hours=1)),
    ]:
        await _record_merge_fixture(db, world.items[(repo, issue)], observed_at=at, fact_time=at,
                                    artifact=f"o/{repo}/pull/{number}")
    counted_first = 30
    if historical_read != "matching":
        counted_first = 25
        stored_size = PullLineSize(all_lines=2030, counted_lines=25, excluded_lines=2005, filtered=True)
        await audit.record_event(
            db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=merged_at, fact_time=merged_at,
            actor=audit.derive_actor(actor_kind="system"), scope_id=scope.id,
            context_snapshot={"artifact": "o/a1/pull/42"},
            after_values={"changed_files": 2, **stored_size.audit_values()},
        )
    await _finish(db, campaign, original)
    github = FakeGithub(
        milestones={"a1": [{"number": 7, "title": "v4.4"}], "a2": [{"number": 2, "title": "v4.4"}]},
        milestone_issues={("a1", 7): [_issue("a1", n, "closed", milestone=7) for n in (1, 2)],
                          ("a2", 2): [_issue("a2", 3, "closed", milestone=2)]},
    )

    async def get_pull(owner, repo, number):
        assert (owner, repo) == ("o", "a1")
        files = cases[number]
        reported_merge_time = merged_at
        if number == 42 and historical_read == "different_merge_time":
            reported_merge_time += timedelta(seconds=1)
        return {"number": number, "state": "closed", "merged": True, "merged_at": reported_merge_time.isoformat() + "Z",
                "base": {"repo": {"full_name": "o/a1"}}, "head": {"sha": head},
                "changed_files": len(files), "additions": sum(file.lines for file in files), "deletions": 0}

    async def get_files(owner, repo, number, changed_files):
        if number == 42 and historical_read == "unfiltered":
            raise GithubClientResponseError("pull files unavailable")
        return cases[number]

    github.get_pull = AsyncMock(side_effect=get_pull)
    github.list_pull_files = AsyncMock(side_effect=get_files)
    github.get_commit_snapshot = AsyncMock(return_value=GithubCommitSnapshot(head, tree))
    github.get_recursive_tree = AsyncMock(return_value={
        path: GithubTreeEntry(path, "100644", "blob", sha) for path, sha in
        [(".gitattributes", root_attrs), ("src/.gitattributes", nested_attrs)]
    })
    blobs = {root_attrs: b"src/*.c linguist-generated=true\ndependencies/* linguist-vendored\n",
             nested_attrs: b"keep.c -linguist-generated\n"}
    github.get_attribute_blob = AsyncMock(side_effect=lambda owner, repo, sha: blobs[sha])
    monkeypatch.setattr(campaigns_api, "github_client", github)

    result = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                               headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert result.status_code == 204, result.text
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert data["snapshot_version"] == 2 and data["snapshot"]["as_of"] == original["as_of"]
    assert (await snapshots._first(db, campaign.id)).payload == original
    size = data["snapshot"]["size"]
    assert size["lines"]["median"] == (counted_first + 11) / 2 and size["lines"]["largest"] == counted_first
    assert [(row["all_lines"], row["counted_lines"], row["excluded_lines"], row["filtered"])
            for row in size["pull_line_sizes"]] == [(2030, counted_first, 2030 - counted_first, True), (170, 11, 159, True)]
    bands = {band["band"]: band["items"] for band in data["snapshot"]["item_time"]["bands"]}
    assert bands == {"0-100": 2, "101-400": 0, "over-400": 0, "unknown": 0}
    assert {call.args for call in github.get_pull.await_args_list} == {("o", "a1", 42), ("o", "a1", 43)}
    expected_file_reads = {43} if historical_read == "different_merge_time" else {42, 43}
    assert {call.args[2] for call in github.list_pull_files.await_args_list} == expected_file_reads
    assert all(call.args == ("o", "a1", head) for call in github.get_commit_snapshot.await_args_list)


@pytest.mark.parametrize("recorded_cause", [None, "Missing boundary case"])
async def test_recompute_adds_review_rounds_by_size_without_moving_the_cutoff(db, world, client, monkeypatch, recorded_cause):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    original = _snapshot(campaign).model_dump(mode="json")
    assert "reviews" not in original
    github = FakeGithub(labelled={"a1": [_issue("a1", 1, "closed"), _issue("a1", 2, "closed")],
                                  "a2": [_issue("a2", 3)]})
    monkeypatch.setattr(campaigns_api, "github_client", github)
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash="fixture-1869")
    db.add(launch)
    await db.flush()

    for repo, issue, pr, verdicts in (
        ("a1", 1, 42, [("a", 1, "accepted", None), ("a", 2, "accepted", None)]),
        ("a1", 2, 43, [("b", 1, "changes_required", None), ("b", 2, "changes_required", recorded_cause),
                       ("b", 3, "changes_required", "Later cause" if recorded_cause else None),
                       ("b", 3, "accepted", None), ("c", 4, "changes_required", None), ("d", 5, "accepted", None)]),
        ("a2", 3, 44, [("e", 11, "accepted", None)]),  # after the frozen cutoff
    ):
        item = await db.get(GithubWorkItem, world.items[(repo, issue)])
        nonce = f"review-fixture-{issue}"
        await _dispatch(db, item, launch.id, START, current_nonce=nonce)
        db.add_all(GithubHeadReview(work_item_id=item.id, dispatch_nonce=nonce, pr_number=pr,
                                   head_sha=head * 40, reviewer_member_id=57, verdict=verdict, cause=cause,
                                   summary="fixture review", evidence_url="https://example.test/review",
                                   created_at=START + timedelta(hours=hour))
                   for head, hour, verdict, cause in verdicts)
        if repo == "a1":
            merged = START + timedelta(hours=6)
            artifact = f"o/{repo}/pull/{pr}"
            await _record_merge_fixture(db, item.id, observed_at=merged, fact_time=merged, artifact=artifact,
                                        launch_attempt=audit.launch_attempt_key(item.id, launch.id))
            size = PullLineSize(all_lines=2030, counted_lines=30, excluded_lines=2000, filtered=True) if pr == 42 else (
                PullLineSize(all_lines=420, counted_lines=420, excluded_lines=None, filtered=False))
            await audit.record_event(
                db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=merged, fact_time=merged,
                actor=audit.derive_actor(actor_kind="system"), scope_id=item.scope_id,
                context_snapshot={"artifact": artifact}, after_values={"changed_files": 2, **size.audit_values()},
            )

    await _finish(db, campaign, original)
    result = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                               headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert result.status_code == 204, result.text
    data = (await client.get(f"{PATH}/{campaign.id}/snapshot")).json()
    assert data["snapshot_version"] == 2 and data["snapshot"]["as_of"] == original["as_of"]
    assert (await snapshots._first(db, campaign.id)).payload == original

    reviews = data["snapshot"]["reviews"]
    overall = reviews["overall"]
    assert overall["rounds"] == {"0": 1, "1": 1, "2": 0, "3+": 1}
    assert overall["median_rounds"] == 1 and overall["first_pass_rate"] == pytest.approx(1 / 3)
    assert (overall["first_pass_accepted"], overall["items"]) == (1, 3)
    expected_causes = [{"cause": None, "count": 2}] if recorded_cause is None else [
        {"cause": recorded_cause, "count": 1}, {"cause": None, "count": 1}]
    assert overall["causes"] == expected_causes
    bands = {row["band"]: row for row in reviews["by_size"]}
    assert {name: row["items"] for name, row in bands.items()} == {"0-100": 1, "101-400": 0, "over-400": 1, "unknown": 1}
    assert bands["0-100"]["first_pass_rate"] == 1
    assert bands["101-400"]["first_pass_rate"] is None
    assert bands["over-400"]["causes"] == expected_causes
    assert bands["unknown"]["rounds"]["0"] == 1


async def test_review_rounds_exclude_members_with_unknown_review_evidence(db, world):
    campaign = await _campaign(db, world)
    twin_scope = TeamGithubScope(preset_id=world.team, repo_owner="O", repo_name="A1",
                                 repo_path="/twin", enabled=True)
    launch = AgentTeamLaunch(preset_id=world.team, plan_hash="fixture-1869-unknown")
    db.add_all([twin_scope, launch])
    await db.flush()
    overlap = await db.get(GithubWorkItem, world.items[("a1", 1)])
    no_attempt = await db.get(GithubWorkItem, world.items[("a1", 2)])
    unbound = await db.get(GithubWorkItem, world.items[("a2", 3)])
    twin = GithubWorkItem(scope_id=twin_scope.id, issue_number=1, issue_title="Twin",
                          issue_url="https://example.test/twin", github_updated_at=START, dispatch_status="pending")
    known = GithubWorkItem(scope_id=world.scopes["a2"], issue_number=4, issue_title="Known",
                           issue_url="https://example.test/known", github_updated_at=START, dispatch_status="pending")
    db.add_all([twin, known])
    await db.flush()
    for item, nonce in ((overlap, "overlap"), (twin, "twin"), (unbound, "bound"), (known, "known")):
        await _dispatch(db, item, launch.id, START, current_nonce=nonce)
    merged = START + timedelta(hours=6)
    artifact = "o/a2/pull/43"
    await _record_merge_fixture(db, unbound.id, observed_at=merged, fact_time=merged, artifact=artifact,
                                launch_attempt=audit.launch_attempt_key(unbound.id, launch.id))
    size = PullLineSize(all_lines=43, counted_lines=43, excluded_lines=None, filtered=False)
    await audit.record_event(
        db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=merged, fact_time=merged,
        actor=audit.derive_actor(actor_kind="system"), scope_id=unbound.scope_id,
        context_snapshot={"artifact": artifact}, after_values={"changed_files": 2, **size.audit_values()},
    )
    recorded_at = START + timedelta(hours=1)
    for item, nonce, head, at, status, ended in (
        (overlap, "overlap", "a", recorded_at, "active", None),
        (no_attempt, "missing", "b", recorded_at, "active", None),
        (unbound, "unrelated", "c", CUTOFF, "active", None),
        (known, "known", "d", recorded_at, "active", None),
        (known, "unrelated", "e", recorded_at, "withdrawn", CUTOFF),
        (known, "unrelated", "f", CUTOFF + timedelta(seconds=1), "active", None),
    ):
        db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce=nonce, pr_number=40 + item.issue_number,
                                head_sha=head * 40, reviewer_member_id=57, verdict="accepted",
                                summary="fixture review", evidence_url="https://example.test/review",
                                created_at=at, status=status, ended_at=ended))
    await db.commit()
    github = FakeGithub(labelled={"a1": [_issue("a1", 1), _issue("a1", 2)],
                                  "a2": [_issue("a2", 3, "closed"), _issue("a2", 4)]})
    reviews = (await snapshots.build_snapshot(db, campaign, github, as_of=CUTOFF)).reviews
    overall = reviews.overall
    assert overall.items == 1
    assert overall.unknown_items == 3
    assert overall.rounds == {"0": 0, "1": 1, "2": 0, "3+": 0}
    assert (overall.median_rounds, overall.first_pass_accepted, overall.first_pass_rate) == (1, 1, 1)
    assert {"no_attempt_recorded", "ambiguous_tracking", "attempt_unproven"} <= set(reviews.unknown_reasons)
    by_size = {row.band: (row.items, row.unknown_items) for row in reviews.by_size}
    assert by_size == {"0-100": (0, 1), "101-400": (0, 0), "over-400": (0, 0), "unknown": (1, 2)}


@pytest.mark.parametrize(("unstable_items", "reason"), [
    pytest.param(set(), "no_attempt_recorded", id="no-attempt"),
    pytest.param({1}, "item_lifetime_changed_during_read", id="unstable-lifetime"),
])
async def test_review_rounds_are_unavailable_when_all_members_are_unknown(unstable_items, reason):
    key = ("o/a1", 1)
    measured = SimpleNamespace(
        members={key}, item_bands={}, gaps=[],
        time_went=SimpleNamespace(unknown_reasons=[]), coverage="partial",
    )
    collected = TeamAttempts(item_identity={1: key}, unstable_items=unstable_items)
    reviews = snapshots._campaign_reviews(measured, collected)
    assert reviews.coverage == "unavailable"
    assert reviews.unknown_reasons == [reason]
    overall = reviews.overall
    assert (overall.items, overall.unknown_items) == (0, 1)
    assert overall.rounds == {"0": 0, "1": 0, "2": 0, "3+": 0}
    assert (overall.median_rounds, overall.first_pass_rate) == (None, None)


@pytest.mark.parametrize("cutoff", [None, "unreadable"])
async def test_recompute_needs_a_readable_original_cutoff(db, world, client, monkeypatch, cutoff):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    campaign = await _campaign(db, world)
    original = _snapshot(campaign).model_dump(mode="json")
    original.pop("as_of")
    if cutoff is not None:
        original["as_of"] = cutoff
    await _finish(db, campaign, original)
    github = FakeGithub()
    monkeypatch.setattr(campaigns_api, "github_client", github)

    result = await client.post(f"{RECOMPUTE}/{campaign.id}/snapshot/recompute",
                               headers={"X-Synth-City-Operator-Token": OPERATOR_KEY})
    assert result.status_code == 409 and result.json()["detail"] == "campaign_snapshot_cutoff_unavailable"
    assert (await _rows(db))[0] == 1 and not getattr(github, "read", [])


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
