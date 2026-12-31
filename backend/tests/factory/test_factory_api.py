"""P01 complete counts, bounded projections, cursor/error and observation contracts."""
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.database import Base
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, FactoryContextKey, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.models import factory_schemas as wire
from app.services import factory_projection_service as projection
from app.services import shared_read_cache as cache_module
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.agent_team_summary_service import agent_team_summary_service
from app.services.factory_audit_service import context_key_for
from app.services.github_dispatch_priority import dispatch_order_key
from app.services.github_plan_refusal_service import record_plan_refusal
from app.services.initial_path_wait import InitialPathReason
from tests.agent_teams.test_agent_team_campaign import store_readings

NOW = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)
PRIVATE = "synthetic-private-forbidden"
# Effort fields that the wire leaves out when they are empty.
OPTIONAL_WORK_ITEM_FIELDS = {
    "scope_default_effort_limit_minutes", "plan_estimate_minutes", "plan_limit_minutes", "plan_refusal",
    "difficulty_provenance", "dispatch_priority", "approximate_effort_used_minutes",
    "approximate_effort_left_minutes",
}

pytestmark = pytest.mark.asyncio


@pytest.fixture
def factory_client(member_client):
    """Every request of this file is a signed-in member's, unless it says otherwise (#2655)."""
    return member_client


@pytest.fixture
def expire_shared_reads(monkeypatch):
    now = 0.0
    monkeypatch.setattr(cache_module, "monotonic", lambda: now)

    def advance():
        nonlocal now
        now += cache_module.READ_TTL_SECONDS

    return advance


async def get_ok(client, path, **params):
    response = await client.get("/api/v1/factory/" + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.invariant
@pytest.mark.parametrize("selector", ["milestone:current", "label:current"])
async def test_work_campaign_scope_matches_progress_and_binds_counts_and_cursor(
    factory_client, factory_store, expire_shared_reads, monkeypatch, selector,
):
    observed = AgentTeamCampaignService()
    monkeypatch.setattr(projection, "agent_team_campaign_service", observed)
    issues = [
        {"number": number, "state": state, "state_reason": reason, "title": f"Scope {number}", "labels": []}
        for number, state, reason in [
            (901, "closed", "completed"), (902, "closed", "completed"), (903, "open", None),
            (904, "closed", "not_planned"), (999, "open", None),
        ]
    ]
    milestone = AsyncMock(return_value=issues)
    label = AsyncMock(return_value=issues)
    # The reading job's client. The Work page itself asks GitHub for nothing (#2682).
    client = SimpleNamespace(
        list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
        list_milestone_issues=milestone, list_label_issues=label, label_exists=AsyncMock(return_value=True))
    now = NOW.replace(tzinfo=None)
    async with factory_store.maker() as db:
        team = AgentTeamPreset(name="Example tooling", parent_issue_url="https://github.com/acme/tool/issues/999")
        db.add(team)
        await db.flush()
        team_id = team.id
        key = await context_key_for(db, "team", team_id)
        campaign = Campaign(preset_id=team_id, team_context_key=key, selector=selector, started_at=now)
        scope = TeamGithubScope(preset_id=team_id, repo_owner="Acme", repo_name="Tool", repo_path="/fake/tool")
        db.add_all([campaign, scope])
        await db.flush()
        scope_id, campaign_id = scope.id, campaign.id
        builder = AgentTeamSlot(preset_id=team_id, display_name="Data builder", provider="codex-cli",
                                repo_id="acme/tool", repo_name="Tool", repo_path="/fake/tool",
                                area_labels=["lane:data"])
        db.add(builder)
        await db.flush()
        builder_id = builder.id
        db.add_all([
            GithubWorkItem(scope_id=scope_id, issue_number=number, issue_title=f"Work {number}",
                           issue_url=f"https://github.com/acme/tool/issues/{number}", github_updated_at=now,
                           dispatch_status=status, owner_slot_id=builder_id if number == 903 else None)
            for number, status in enumerate(["merged", "completed", "dispatched", *(["cancelled"] * 10)], 901)
        ])
        # Another team can watch the same GitHub repository and issue.
        foreign = TeamGithubScope(preset_id=factory_store.ids.teams[1], repo_owner="acme", repo_name="tool",
                                  repo_path="/fake/foreign-tool")
        db.add(foreign)
        await db.flush()
        db.add_all([
            GithubWorkItem(scope_id=foreign.id, issue_number=number, issue_title="Other team",
                           issue_url=f"https://github.com/acme/tool/issues/{number}", github_updated_at=now,
                           dispatch_status="pending")
            for number in (903, 9054)
        ])
        await db.commit()
        await store_readings(db, client, every_scope=False)
    params = {"campaign_id": campaign_id, "limit": 1}
    page = await get_ok(factory_client, "work-items", **params)
    assert page["total"] == page["counts"]["total"] == 3
    assert {name: page["campaign"][name] for name in ("id", "selector", "in_scope", "done", "not_started")} == {
        "id": campaign_id, "selector": selector, "in_scope": 3, "done": 2, "not_started": []}
    assert page["items"][0]["team"]["id"] == team_id
    assert (label if selector.startswith("label:") else milestone).await_count == 1
    rest = await get_ok(factory_client, "work-items", campaign_id=campaign_id, cursor=page["next_cursor"])
    assert {row["item"]["issue_number"] for row in page["items"] + rest["items"]} == {901, 902, 903}
    finished = await get_ok(factory_client, "work-items", campaign_id=campaign_id, category="finished")
    assert {row["item"]["issue_number"] for row in finished["items"]} == {901, 902, 904}
    assert finished["campaign"]["in_scope"] == 3
    all_time = await get_ok(factory_client, "work-items", team_id=team_id)
    assert all_time["total"] == 13 and "campaign" not in all_time
    for filters, status, code in [
        ({"team_id": team_id, "cursor": page["next_cursor"]}, 422, "invalid_cursor"),
        ({"campaign_id": campaign_id, "team_id": factory_store.ids.teams[1]}, 422, "invalid_filter"),
        ({"campaign_id": 999999}, 404, "resource_not_found"),
        ({"campaign_id": 0}, 422, "invalid_filter"),
    ]:
        response = await factory_client.get("/api/v1/factory/work-items", params=filters)
        assert response.status_code == status and response.json()["detail"]["code"] == code

    for number, labels, state in [
        (9050, [], "open"),
        (9051, ["albiex-synth-city-design"], "open"),
        (9052, ["albiex-synth-city-ready", "lane:data"], "open"),
        (9053, ["albiex-synth-city-ready"], "open"),
        (9054, ["albiex-synth-city-ready"], "open"),
        (9055, [], "closed"),
    ]:
        issues.append({"number": number, "title": f"Not tracked {number}", "state": state,
                       "labels": [{"name": label} for label in labels]})
    scope_params = {"campaign_id": campaign_id, "team_id": team_id, "scope_id": scope_id}
    issue_read = label if selector.startswith("label:") else milestone
    async with factory_store.maker() as db:
        await store_readings(db, client, at=datetime.now(timezone.utc) + timedelta(hours=1), every_scope=False)
    reads_before = issue_read.await_count
    expire_shared_reads()
    shown = await get_ok(factory_client, "work-items", **scope_params)
    assert shown["total"] == 3 and shown["campaign"]["in_scope"] == 8
    rows = shown["campaign"]["not_started"]
    assert {row["dependencies"]["text"] for row in rows} == {"Links not read"}  # this GitHub gives no links
    assert {row["issue_number"]: row["reason"] for row in rows} == {
        9050: "dispatch_label_missing",
        9051: "design_label",
        9052: "waiting_for_builder",
        9053: "ready",
        9054: "scope_filtered",
    }
    assert rows[2] == {
        "issue_number": 9052, "title": "Not tracked 9052", "repository": {"owner": "Acme", "name": "Tool"},
        "labels": ["albiex-synth-city-ready", "lane:data"], "reason": "waiting_for_builder", "lanes": ["lane:data"],
        "dependencies": rows[2]["dependencies"],
    }
    async with factory_store.maker() as db:
        summary = await observed.summary(db, team_id)
    assert shown["campaign"]["done"] == summary.done_count == 2 and summary.not_started_count == 5
    active = await get_ok(factory_client, "work-items", **scope_params, category="open")
    assert active["total"] == 1 and active["campaign"]["not_started"] == rows
    issue_only = await get_ok(factory_client, "work-items", **scope_params, issue_number=9052)
    assert issue_only["total"] == 0 and issue_only["campaign"]["not_started"] == [rows[2]]
    for filters in [{"category": "finished"}, {"owner_slot_id": builder_id}, {"provider": "codex-cli"}]:
        hidden = await get_ok(factory_client, "work-items", **scope_params, **filters)
        assert "not_started" not in hidden["campaign"]
    async with factory_store.maker() as db:
        with pytest.raises(projection.FactoryReadError) as forbidden:
            await projection.work_list(db, wire.WorkFilters(campaign_id=campaign_id), 50, None,
                                       frozenset({factory_store.ids.teams[1]}))
        assert forbidden.value.status == 404
    assert issue_read.await_count == reads_before
    async with factory_store.maker() as db:
        await db.execute(update(FactoryContextKey).where(FactoryContextKey.context_key == key).values(retired_at=now))
        await db.commit()
    expire_shared_reads()
    retired = await factory_client.get("/api/v1/factory/work-items", params=params)
    assert retired.status_code == 404 and retired.json()["detail"]["code"] == "resource_not_found"


async def stored_campaign(factory_store, monkeypatch, *, status="active"):
    """A campaign team whose readings the job stored, then fresh service objects and a GitHub that must not be read."""
    async with factory_store.maker() as db:
        team = AgentTeamPreset(name="Stored", backlog_milestone="current", autonomy_enabled=True)
        db.add(team)
        await db.flush()
        campaign = Campaign(preset_id=team.id, team_context_key=await context_key_for(db, "team", team.id),
                            selector="milestone:current", status=status, started_at=NOW.replace(tzinfo=None))
        db.add_all([campaign, TeamGithubScope(preset_id=team.id, repo_owner="acme", repo_name="stored",
                                              repo_path="/fake/stored", enabled=True)])
        await db.commit()
        team_id, campaign_id = team.id, campaign.id
        issues = [{"number": number, "title": f"Stored {number}", "state": "open", "labels": []} for number in (1, 2)]
        await store_readings(db, SimpleNamespace(
            list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
            list_milestone_issues=AsyncMock(return_value=issues)), every_scope=False)
    github = AsyncMock(side_effect=AssertionError("a page must not read this campaign from GitHub"))
    monkeypatch.setattr(projection.campaigns, "members", github)
    monkeypatch.setattr(projection, "agent_team_campaign_service", AgentTeamCampaignService())
    monkeypatch.setattr(agent_team_summary_service, "campaign", AgentTeamCampaignService())
    return team_id, campaign_id, github


async def overview_campaign(client, team_id):
    response = await client.get(f"/api/v1/agent-teams/presets/{team_id}/summary")
    assert response.status_code == 200, response.text
    return response.json()["campaign"]


async def finish_while_reading(factory_store, monkeypatch, campaign_id):
    """The team has its own empty reading, and the campaign finishes after a page selected it (#2916)."""
    async def set_status(status):
        async with factory_store.maker() as db:
            await db.execute(update(Campaign).where(Campaign.id == campaign_id).values(status=status))
            await db.commit()

    def finishes_first(read):
        async def wrapped(db, scopes):
            await set_status("finished")
            return await read(db, scopes)
        return wrapped

    await set_status("finished")
    async with factory_store.maker() as db:
        await store_readings(db, SimpleNamespace(
            list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
            list_milestone_issues=AsyncMock(return_value=[])), every_scope=False)
    await set_status("finishing")
    for service in (projection.agent_team_campaign_service, agent_team_summary_service.campaign):
        monkeypatch.setattr(service, "stored_observations", finishes_first(service.stored_observations))
    return set_status


@pytest.mark.invariant
@pytest.mark.parametrize("finishes", [False, True], ids=["unchanged", "finishes-while-reading"])
async def test_overview_and_work_answer_from_a_stored_reading(factory_client, factory_store, monkeypatch, finishes):
    team_id, campaign_id, github = await stored_campaign(factory_store, monkeypatch)
    set_status = await finish_while_reading(factory_store, monkeypatch, campaign_id) if finishes else None

    overview = await overview_campaign(factory_client, team_id)
    if set_status:
        await set_status("finishing")
    work = await get_ok(factory_client, "work-items", campaign_id=campaign_id)

    assert (overview["backlog_state"], overview["in_scope_count"]) == ("available", 2)
    assert work["campaign"]["in_scope"] == 2
    assert github.await_count == 0


@pytest.mark.invariant
async def test_a_team_with_only_finished_campaigns_keeps_its_counts(factory_client, factory_store, monkeypatch):
    team_id, campaign_id, github = await stored_campaign(factory_store, monkeypatch, status="finished")

    overview = await overview_campaign(factory_client, team_id)

    assert (overview["backlog_state"], overview["in_scope_count"]) == ("available", 2)
    assert github.await_count == 0
    # The finished campaign itself has no stored reading here and no finish result.
    work = await get_ok(factory_client, "work-items", campaign_id=campaign_id)
    assert (work["campaign"]["in_scope"], work["campaign"]["note"]) == (None, "not_recorded")
    assert github.await_count == 0


@pytest.mark.invariant
async def test_ci_signal_reaches_work_list_and_detail_with_safe_reason(factory_client, factory_store, expire_shared_reads):
    item_id = factory_store.ids.by_status["verifying"]
    since = datetime.utcnow() - timedelta(minutes=16)
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(
            checks_unavailable_since=since, checks_unavailable_reason=PRIVATE))
        await db.commit()
    detail = await get_ok(factory_client, f"work-items/{item_id}")
    item = detail["work_item"]["item"]
    signal = item["required_ci_unreadable"]
    assert signal["code"] == "required_ci_unreadable"
    assert signal["label"] == "Required CI cannot be read"
    assert signal["reason"] == item["checks_unavailable_reason"] == "unknown"
    assert signal["next_steps"]
    listing = await get_ok(factory_client, "work-items", category="active", limit=100)
    row = next(row for row in listing["items"] if row["item"]["id"] == item_id)
    assert row["item"]["required_ci_unreadable"] == signal
    assert PRIVATE not in json.dumps(detail) and PRIVATE not in json.dumps(listing)
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(
            checks_unavailable_since=None, checks_unavailable_reason=None))
        await db.commit()
    expire_shared_reads()
    cleared = (await get_ok(factory_client, f"work-items/{item_id}"))["work_item"]["item"]
    assert cleared["required_ci_unreadable"] is None and cleared["checks_unavailable_since"] is None


@pytest.mark.invariant
@pytest.mark.parametrize(("status", "note", "actor", "code", "summary"), [
    ("verifying", "PR #42 is draft. The owner must mark it ready.", "owner", "pr_draft",
     "The pull request is a draft. The owner must mark it ready."),
    ("verifying", f"Required GitHub checks blocked: {PRIVATE}: missing", "unknown", "required_check_missing",
     "One or more configured required checks are missing on the candidate commit."),
    ("verifying", f"GitHub checks inconclusive: {PRIVATE} (cancelled). Required CI remains blocked.", "unknown",
     "required_checks_inconclusive", "A required check was inconclusive and still needs a successful result."),
    ("verifying", f"GitHub checks are unavailable; will poll again: {PRIVATE}", "unknown", "required_ci_unreadable",
     "Required GitHub check evidence could not be read."),
    ("verifying", "Required CI observation was deferred. The controller will check again.", "unknown",
     "ci_observation_deferred", "The required check observation could not be completed. The controller will check again."),
    ("ready_for_review", f"PR #42 is held for independent review. Hold label: {PRIVATE}.", "human",
     "independent_review_hold", "The pull request is held for independent review."),
    ("ready_for_review", f"initial_paths_inconclusive: {PRIVATE}", "controller", "initial_paths_inconclusive",
     "The path comparison is inconclusive. The controller will recheck. "
     "If it persists, the Leader should ask the Supervisor to investigate."),
    *(("ready_for_review", reason.note, reason.actor, reason.code, reason.summary) for reason in InitialPathReason),
    ("ready_for_review", "PR #42 is ready for review.", "unknown", "auto_merge_pending",
     "Waiting for the controller to evaluate automatic merge."),
    ("ready_for_review", f"Transient merge failure: {PRIVATE}", "unknown", "auto_merge_retry_pending",
     "The last automatic merge attempt failed temporarily. The controller will try again."),
    ("ready_for_review", f"Auto-merge retry budget exhausted after transient merge failure: {PRIVATE}", "human",
     "auto_merge_retries_exhausted", "Automatic merge exhausted its retries. A human must review the merge failure."),
    ("verifying", PRIVATE, "unknown", "no_head_recorded", "No verification head is recorded yet."),
])
async def test_work_projects_safe_verification_and_merge_waits(
    factory_client, factory_store, status, note, actor, code, summary,
):
    item_id = factory_store.ids.by_status["verifying"]
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.pr_number = 42
        item.dispatch_status = status
        item.status_note = note
        scope_id, issue_number = item.scope_id, item.issue_number
        scope = await db.get(TeamGithubScope, scope_id)
        scope.merge_policy = "auto"
        await db.commit()

    detail = await get_ok(factory_client, f"work-items/{item_id}")
    expected = {"actor": actor, "reason_code": code, "summary": summary}
    listing = await get_ok(factory_client, "work-items", scope_id=scope_id, issue_number=issue_number)
    row = next(row for row in listing["items"] if row["item"]["id"] == item_id)
    for shown in (detail["work_item"]["waiting"], row["waiting"]):
        assert {key: value for key, value in shown.items() if key != "name"} == expected
        assert (shown["name"] is not None) == (actor == "owner")  # #2140: only an owner action is named here
    assert PRIVATE not in json.dumps(detail) and PRIVATE not in json.dumps(listing)


@pytest.mark.invariant
@pytest.mark.parametrize("current_head", [True, False])
async def test_work_uses_an_inconclusive_registration_note_only_for_the_current_head(
    factory_client, factory_store, current_head,
):
    item_id = factory_store.ids.by_status["verifying"]
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.pr_number = 42
        item.verification_head_sha = "a" * 40
        item.status_note = "GitHub checks are still running."
        item.initial_paths_readiness = {
            "head": item.verification_head_sha if current_head else "b" * 40,
            "note": InitialPathReason.INITIAL_PATHS_PR_CHANGED.note,
            "comparison": None,
        }
        await db.commit()
    waiting = (await get_ok(factory_client, f"work-items/{item_id}"))["work_item"]["waiting"]
    if current_head:
        assert waiting == {"actor": "controller", "reason_code": "initial_paths_pr_changed", "name": None,
                           "summary": "The PR changed during the comparison. The controller will recheck on its next poll."}
    else:
        assert waiting["reason_code"] != "initial_paths_pr_changed"


@pytest.mark.invariant
@pytest.mark.parametrize(("pool", "pending_reason", "workspace_reason", "paused", "expected"), [
    (("disabled", "disabled"), "queued_no_workspace", "no_free_workspace", False, (2, 0)),
    (("leased", "leased"), "queued_no_workspace", "no_free_workspace", False, (0, 2)),
    (("disabled_leased",), "queued_no_workspace", "no_free_workspace", False, (0, 1)),
    (("disabled", "leased", "leased"), "queued_no_workspace", None, False, (1, 2)),
    (("disabled", "leased", "free"), "queued_no_workspace", "no_free_workspace", False, None),
    (("disabled", "leased"), "queued_slot_busy", "no_free_workspace", False, None),
    (("disabled", "leased"), "queued_no_workspace", "workspace_missing", False, None),
    (("disabled", "leased"), "queued_no_workspace", "no_free_workspace", True, None),
    ((), "queued_no_workspace", "no_free_workspace", False, None),
])
async def test_work_projects_scope_workspace_wait_in_list_and_detail(
    factory_client, factory_store, pool, pending_reason, workspace_reason, paused, expected,
):
    item_id = factory_store.ids.by_status["pending"]
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.pending_reason = pending_reason
        item.workspace_wait_reason = workspace_reason
        scope_id, issue_number = item.scope_id, item.issue_number
        scope = await db.get(TeamGithubScope, scope_id)
        team = await db.get(AgentTeamPreset, scope.preset_id)
        team.dispatch_paused = paused
        for index, state in enumerate(pool):
            lease = None
            if state in {"leased", "disabled_leased"}:
                holder = GithubWorkItem(
                    scope_id=scope_id, issue_number=1000 + index, issue_title="Workspace holder",
                    issue_url="https://example.test/holder", github_updated_at=datetime.utcnow(),
                    dispatch_status="dispatched",
                )
                db.add(holder)
                await db.flush()
                lease = holder.id
            db.add(GithubWorkspace(
                scope_id=scope_id, path=f"/private/{PRIVATE}-{index}",
                enabled=state not in {"disabled", "disabled_leased"}, leased_item_id=lease,
                lease_token=PRIVATE if lease else None,
            ))
        foreign_scope = next(value for value in factory_store.ids.scopes if value != scope_id)
        db.add_all([
            GithubWorkspace(scope_id=foreign_scope, path=f"/private/{PRIVATE}-other"),
            GithubWorkspace(scope_id=scope_id, path=f"/private/{PRIVATE}-primary", kind="primary"),
            GithubWorkspace(scope_id=scope_id, path=f"/private/{PRIVATE}-manual", dispatchable=False),
        ])
        await db.commit()

    if expected is None:
        waiting = {"actor": "unknown", "reason_code": "work_queued", "summary": "Waiting for dispatch.", "name": None}
    else:
        disabled, leased = expected
        waiting = {
            "actor": "unknown",
            "reason_code": "queued_no_workspace",
            "summary": f"No dispatch workspace is available. The pool has {disabled} disabled and {leased} leased.",
            "name": None,
        }
    detail = await get_ok(factory_client, f"work-items/{item_id}")
    listing = await get_ok(factory_client, "work-items", scope_id=scope_id, issue_number=issue_number)
    assert detail["work_item"]["waiting"] == waiting
    assert [row["waiting"] for row in listing["items"]] == [waiting]
    assert PRIVATE not in json.dumps(detail) and PRIVATE not in json.dumps(listing)


@pytest.mark.invariant
async def test_work_says_that_another_factory_has_a_ready_label_on_the_issue(factory_client, factory_store):
    item_id = factory_store.ids.by_status["pending"]
    async with factory_store.maker() as db:
        (await db.get(GithubWorkItem, item_id)).pending_reason = "other_factory_label"
        await db.commit()

    detail = await get_ok(factory_client, f"work-items/{item_id}")

    assert detail["work_item"]["waiting"] == {
        "actor": "human", "reason_code": "other_factory_label", "name": None,
        "summary": "This issue also has the ready label of another factory. Remove one of the two."}


@pytest.mark.invariant
async def test_work_detail_only_projects_current_first_plan_comparison(factory_client, factory_store, expire_shared_reads):
    item_id = factory_store.ids.by_status["verifying"]
    head, base = "a" * 40, "b" * 40
    comparison = {"head_sha": head, "base_sha": base, "in_scope": ["src/in.py"],
                  "approved_companions": ["tests/test_in.py"], "outside_scope": ["src/out.py"],
                  "note": "initial_paths_out_of_scope: 'src/out.py'"}
    assert "initial_path_comparison" not in await get_ok(factory_client, f"work-items/{item_id}")
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.pr_number = 42
        item.initial_paths_readiness = {"head": head, "base": base, "comparison": comparison, "private": PRIVATE}
        item.verification_head_sha = head
        await db.commit()
        expire_shared_reads()
        detail = await get_ok(factory_client, f"work-items/{item_id}")
        assert detail["initial_path_comparison"] == comparison
        assert PRIVATE not in json.dumps(detail)
        listing = await get_ok(factory_client, "work-items", category="active", limit=100)
        assert "initial_path_comparison" not in json.dumps(listing)
        item.verification_head_sha = "c" * 40
        await db.commit()
        expire_shared_reads()
        assert "initial_path_comparison" not in await get_ok(factory_client, f"work-items/{item_id}")
        item.verification_head_sha, item.active_scope_revision = head, 1
        await db.commit()
        expire_shared_reads()
        assert "initial_path_comparison" not in await get_ok(factory_client, f"work-items/{item_id}")


async def test_work_projects_accepted_and_defaulted_effort_limits(factory_client, factory_store, expire_shared_reads):
    estimated = factory_store.ids.by_status["dispatched"]
    defaulted = factory_store.ids.by_status["verifying"]
    async with factory_store.maker() as db:
        legacy = await db.scalar(select(GithubWorkItem.id).where(
            GithubWorkItem.dispatch_status == "verifying", GithubWorkItem.id != defaulted).limit(1))
        scope_id = await db.scalar(select(GithubWorkItem.scope_id).where(GithubWorkItem.id == estimated))
        await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(
            max_item_effort_minutes=120, max_plan_estimate_minutes=45))
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == estimated).values(
            effort_estimate_minutes=40, effort_limit_minutes=40, effort_extension_minutes=10,
            effort_elapsed_seconds=12 * 60 + 30))
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == defaulted).values(
            effort_estimate_minutes=None, effort_limit_minutes=75))
        await db.commit()

    listing = await get_ok(factory_client, "work-items", category="active", limit=100)
    rows = {row["item"]["id"]: row["item"] for row in listing["items"]}
    item = (await get_ok(factory_client, f"work-items/{estimated}"))["work_item"]["item"]
    assert rows[estimated] == item
    assert (item["plan_estimate_minutes"], item["plan_limit_minutes"]) == (40, 45)
    assert (item["approximate_effort_used_minutes"], item["approximate_effort_left_minutes"]) == (13, 37)
    field = "scope_default_effort_limit_minutes"
    assert field not in item
    default = (await get_ok(factory_client, f"work-items/{defaulted}"))["work_item"]["item"]
    assert rows[defaulted] == default
    assert default[field] == 75
    assert "plan_estimate_minutes" not in default and "plan_limit_minutes" not in default
    historical = (await get_ok(factory_client, f"work-items/{legacy}"))["work_item"]["item"]
    assert rows[legacy] == historical
    assert field not in historical
    assert "approximate_effort_used_minutes" not in historical
    # The plan limit is the smaller of the plan limit and the item ceiling, as the plan check reads it.
    async with factory_store.maker() as db:
        await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(max_item_effort_minutes=30))
        await db.commit()
    expire_shared_reads()
    capped = (await get_ok(factory_client, f"work-items/{estimated}"))["work_item"]["item"]
    assert capped["plan_limit_minutes"] == 30


@pytest.mark.invariant
async def test_work_projects_only_the_current_attempts_latest_plan_refusal(factory_client, factory_store, expire_shared_reads):
    item_id = factory_store.ids.by_status["dispatched"]
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.dispatch_nonce = PRIVATE
        await record_plan_refusal(db, item, 51, 45, already_admitted=False)
        await record_plan_refusal(db, item, 60.5, 45, already_admitted=False)
        await db.commit()

    detail = await get_ok(factory_client, f"work-items/{item_id}")
    listing = await get_ok(factory_client, "work-items", category="active", limit=100)
    expected = {
        "code": "plan_estimate_exceeds_limit",
        "estimate_minutes": 60.5,
        "limit_minutes": 45,
        "split_suggestion": "Split the issue into parts estimated at 45 active minutes or less.",
    }
    row = next(row for row in listing["items"] if row["item"]["id"] == item_id)
    assert row["item"]["plan_refusal"] == detail["work_item"]["item"]["plan_refusal"] == expected
    assert PRIVATE not in json.dumps(detail) and PRIVATE not in json.dumps(listing)

    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, item_id)
        item.dispatch_nonce = "synthetic-next-attempt"
        await db.commit()
    expire_shared_reads()
    detail = await get_ok(factory_client, f"work-items/{item_id}")
    assert "plan_refusal" not in detail["work_item"]["item"]


async def test_complete_counts_and_timestamp_id_pagination(factory_client, factory_store):
    first = await get_ok(factory_client, "work-items", limit=100)
    assert first["total"] == 132
    assert len(first["items"]) == 100
    assert first["has_more"] and first["next_cursor"]
    assert sum(first["counts"][c] for c in (*projection.CATEGORY_STATUSES, "unknown")) == 132
    second = await get_ok(factory_client, "work-items", limit=100, cursor=first["next_cursor"])
    assert second["total"] == 132
    assert len(second["items"]) == 32
    assert not second["has_more"] and second["next_cursor"] is None
    rows = first["items"] + second["items"]
    ids = [r["item"]["id"] for r in rows]
    assert ids == sorted(factory_store.ids.items, reverse=True)
    assert len(set(ids)) == 132
    overview = await get_ok(factory_client, "overview")
    assert overview["counts"] == first["counts"]
    assert first["generated_at"].endswith("Z")


@pytest.mark.parametrize("order", ["priority", "status"])
async def test_global_work_order_and_cursor(factory_client, factory_store, order):
    team = factory_store.ids.teams[0]
    ids = factory_store.ids.items
    async with factory_store.maker() as db:
        for offset, priority in ((0, 1), (2, 1), (4, 1), (6, 9999), (8, 10001), (10, 0)):
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == ids[offset]).values(
                dispatch_priority=priority, updated_at=NOW.replace(tzinfo=None) + timedelta(days=offset == 0)))
        await db.commit()
    if order == "status":
        # A split parent is escalated but displays as split (#1904); status sort must follow the display.
        before = await get_ok(factory_client, "work-items", team_id=team, category="attention", limit=100)
        parent = before["items"][0]["item"]
        async with factory_store.maker() as db:
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == parent["id"]).values(
                attention_disposition={"kind": "split", "part_issue_numbers": [parent["issue_number"] + 1000,
                                                                               parent["issue_number"] + 1001],
                                       "reason": "test split"}))
            await db.commit()
    baseline = await get_ok(factory_client, "work-items", team_id=team, limit=100)
    original = baseline["items"]  # already in descending updated_at, id order
    if order == "status":
        assert any(row["category"] == "split" for row in original)
    rank = [*projection.BOARD_STATUS_ORDER, "unknown"]
    expected = sorted(original, key=lambda row: row["item"].get("dispatch_priority", 10000)
                      if order == "priority" else rank.index(row["category"]))
    params = {"sort": order, "team_id": team, "limit": 2}
    first = await get_ok(factory_client, "work-items", **params)
    cursor = first["next_cursor"]
    for changed in ({"sort": "updated"}, {"sort": "status" if order == "priority" else "priority"},
                    {"team_id": factory_store.ids.teams[1]}):
        response = await factory_client.get("/api/v1/factory/work-items", params={**params, **changed, "cursor": cursor})
        assert response.status_code == 422 and response.json()["detail"]["code"] == "invalid_cursor"
    rows = first["items"]
    while cursor:
        page = await get_ok(factory_client, "work-items", sort=order, team_id=team, limit=17, cursor=cursor)
        assert page["filters"]["sort"] == order and page["total"] == len(original)
        rows.extend(page["items"])
        cursor = page["next_cursor"]
    assert [r["item"]["id"] for r in rows] == [r["item"]["id"] for r in expected]
    if order == "priority":
        assert [r["item"]["id"] for r in rows[:4]] == [ids[0], ids[4], ids[2], ids[6]]
        assert all("dispatch_priority" not in r["item"] for r in rows[4:])


async def test_category_counts_cover_complete_selected_set(factory_client):
    statuses = tuple(projection.STATUS_CATEGORY) + ("future_status",)
    for category in (*projection.CATEGORY_STATUSES, "unknown"):
        response = await get_ok(factory_client, "work-items", category=category, limit=1)
        expected = sum(1 for i in range(132) if projection.STATUS_CATEGORY.get(
            statuses[i % len(statuses)], "unknown") == category)
        assert response["total"] == expected
        assert response["counts"][category] == expected
        assert response["counts"]["total"] == expected
        assert len(response["items"]) == 1
        assert response["items"][0]["category"] == category


@pytest.mark.parametrize("category", ["split", "waiting"])
async def test_split_and_waiting_categories_are_accepted_by_the_route(factory_client, category):
    # #1905: the Overview links to these two lists; the route used to refuse them with 422.
    response = await get_ok(factory_client, "work-items", category=category, limit=1)
    assert response["filters"]["category"] == category
    assert response["items"] == []  # no work item of the fixture is split or held
    assert response["counts"].get(category, 0) == 0


async def test_open_category_is_every_item_that_is_not_finished(factory_client, factory_store):
    statuses = tuple(projection.STATUS_CATEGORY) + ("future_status",)
    expected = sum(1 for i in range(132) if projection.STATUS_CATEGORY.get(
        statuses[i % len(statuses)], "unknown") != "finished")
    first = await get_ok(factory_client, "work-items", category="open", limit=60)
    assert first["filters"]["category"] == "open"
    assert first["total"] == expected
    assert first["counts"]["total"] == expected and first["counts"]["finished"] == 0
    assert first["has_more"] and first["next_cursor"]
    second = await get_ok(factory_client, "work-items", category="open", limit=60, cursor=first["next_cursor"])
    rows = first["items"] + second["items"]
    ids = [r["item"]["id"] for r in rows]
    assert len(ids) == len(set(ids)) == expected
    assert ids == sorted(ids, reverse=True)
    assert all(r["category"] != "finished" for r in rows)
    assert not {"merged", "completed", "cancelled"} & {r["item"]["dispatch_status"] for r in rows}
    # A status that Deck does not know yet is not finished, so it is open.
    assert "future_status" in {r["item"]["dispatch_status"] for r in rows}
    assert {r["category"] for r in rows} == {"queued", "active", "review", "attention", "unknown"}


async def test_issue_number_filters_before_counts_and_pagination(factory_client, factory_store):
    ids = factory_store.ids
    number = ids.items[0]
    stamp = NOW - timedelta(days=1)
    async with factory_store.maker() as db:
        # A newer, unrelated Factory item has this ID (and a prefix-matching issue number).
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == number)
                         .values(issue_number=1000 + number))
        matches = [GithubWorkItem(
            scope_id=scope, issue_number=number, issue_title="Matching issue",
            issue_url=f"https://github.com/fixture/{repo}/issues/{number}",
            github_updated_at=stamp, updated_at=stamp, dispatch_status=status,
        ) for scope, repo, status in zip(ids.scopes, ("shared", "shared", "paused"),
                                         ("dispatched", "dispatched", "completed"), strict=True)]
        db.add_all(matches)
        await db.commit()

    first = await get_ok(factory_client, "work-items", issue_number=number, limit=1)
    cursor = first["next_cursor"]
    assert first["filters"]["issue_number"] == number and cursor
    second = await get_ok(factory_client, "work-items", issue_number=number, cursor=cursor, limit=2)
    assert not second["has_more"]
    assert first["counts"] == second["counts"]
    assert first["total"] == first["counts"]["total"] == 3
    assert first["counts"]["active"] == 2 and first["counts"]["finished"] == 1
    assert [r["item"]["id"] for r in first["items"] + second["items"]] == [m.id for m in reversed(matches)]

    opened = await get_ok(factory_client, "work-items", issue_number=number, team_id=ids.teams[0], category="open")
    assert opened["total"] == opened["counts"]["active"] == 1 and opened["counts"]["finished"] == 0
    assert [r["item"]["id"] for r in opened["items"]] == [matches[0].id]
    scoped = await get_ok(factory_client, "work-items", issue_number=number, scope_id=ids.scopes[2])
    assert [r["item"]["id"] for r in scoped["items"]] == [matches[2].id]

    for changed in ({}, {"issue_number": number + 1}):
        response = await factory_client.get("/api/v1/factory/work-items", params=dict(changed, cursor=cursor))
        assert response.status_code == 422 and response.json()["detail"]["code"] == "invalid_cursor"


async def test_shared_reads_never_mix_owner_and_issue_number_filters(factory_client, factory_store):
    # Both optional filters drop out of model_dump() when unset; the shared-read key must still
    # tell owner_slot_id=N from issue_number=N within one cache window.
    value = factory_store.ids.items[0]
    by_owner = await get_ok(factory_client, "work-items", owner_slot_id=value)
    by_issue = await get_ok(factory_client, "work-items", issue_number=value)
    assert by_owner["filters"].get("owner_slot_id") == value and "issue_number" not in by_owner["filters"]
    assert by_issue["filters"].get("issue_number") == value and "owner_slot_id" not in by_issue["filters"]


async def test_provider_filter_matches_only_current_owner_and_repo_roster(factory_client, factory_store, expire_shared_reads):
    response = await get_ok(factory_client, "work-items", provider="codex-cli", limit=100)
    assert response["total"] == sum(i % 7 != 0 for i in range(132))
    assert all(r["owner"]["configured_provider"] == "codex-cli" for r in response["items"])
    assert (await get_ok(factory_client, "work-items", provider="claude-code"))["total"] == 0
    assert (await get_ok(factory_client, "repositories", provider="codex-cli"))["total"] == 3
    async with factory_store.maker() as db:
        owner = await db.get(AgentTeamSlot, factory_store.ids.owners[0])
        owner.provider = "claude-code"
        await db.commit()
    expire_shared_reads()
    changed = await get_ok(factory_client, "work-items", provider="codex-cli", limit=100)
    assert 0 < changed["total"] < response["total"]


async def test_owner_queue_filters_rank_pagination_and_rejects_stale_cursor(factory_client, factory_store, expire_shared_reads):
    ids = factory_store.ids
    owner = ids.leaders[0]
    scope, second_scope = ids.scopes[0], ids.scopes[2]
    async with factory_store.maker() as db:
        queued = [GithubWorkItem(scope_id=s, issue_number=n, issue_title=f"Owner queue {n}",
                  issue_url=f"https://github.com/fixture/shared/issues/{n}",
                  github_updated_at=NOW, dispatch_status="pending",
                  owner_slot_id=owner, dispatch_priority=priority)
                  for s, n, priority in [(scope, 940, None), (scope, 941, 9),
                                         (scope, 942, 2), (second_scope, 943, 2)]]
        active = GithubWorkItem(scope_id=scope, issue_number=945, issue_title="Current work",
                                issue_url="https://github.com/fixture/shared/issues/945",
                                github_updated_at=NOW, dispatch_status="dispatched", owner_slot_id=owner)
        db.add_all([*queued, active])
        await db.commit()
        ranked = [(row.id, rank) for rank, row in enumerate(
            sorted((row for row in queued if row.scope_id == scope), key=dispatch_order_key), 1)]

    selected = dict(owner_slot_id=owner, team_id=ids.teams[0], scope_id=scope, provider="claude-code")
    current = await get_ok(factory_client, "work-items", **selected)
    assert {row["item"]["id"] for row in current["items"]} == {active.id, *(item for item, _ in ranked)}
    assert all(row["owner"]["slot_id"] == owner for row in current["items"])
    assert "owner_queue_position" not in next(row for row in current["items"] if row["item"]["id"] == active.id)
    empty = await get_ok(factory_client, "work-items", **(selected | {"provider": "codex-cli"}))
    assert empty["total"] == 0
    queue = dict(selected, category="queued")
    all_queues = await get_ok(factory_client, "work-items", owner_slot_id=owner, category="queued")
    assert [(row["repository"]["scope_id"], row["owner_queue_position"]) for row in all_queues["items"]] == [
        (scope, 1), (scope, 2), (scope, 3), (second_scope, 1)]
    first = await get_ok(factory_client, "work-items", **queue, limit=1)
    cursor = first["next_cursor"]
    assert first["filters"]["owner_slot_id"] == owner
    assert cursor and first["total"] == len(ranked)
    second = await get_ok(factory_client, "work-items", **queue, limit=2, cursor=cursor)
    assert [(r["item"]["id"], r["owner_queue_position"]) for r in first["items"] + second["items"]] == ranked

    async with factory_store.maker() as db:
        (await db.get(GithubWorkItem, queued[0].id)).dispatch_priority = 1
        await db.commit()
    expire_shared_reads()
    stale = await factory_client.get("/api/v1/factory/work-items", params=dict(queue, cursor=cursor))
    assert stale.status_code == 422 and stale.json()["detail"]["code"] == "invalid_cursor"
    priority_changed = await get_ok(factory_client, "work-items", **queue, limit=1)
    assert priority_changed["items"][0]["item"]["id"] == queued[0].id
    async with factory_store.maker() as db:
        (await db.get(GithubWorkItem, queued[1].id)).owner_slot_id = ids.owners[0]
        await db.commit()
    expire_shared_reads()
    refreshed = await get_ok(factory_client, "work-items", **queue)
    assert [(r["item"]["id"], r["owner_queue_position"]) for r in refreshed["items"]] == [
        (queued[0].id, 1), (queued[2].id, 2)]


async def test_owner_filter_rejects_unknown_or_foreign_slot(factory_client, factory_store):
    ids = factory_store.ids
    cases = [
        ("scope_id", True, 404, "resource_not_found"),
        ("scope_id", False, 422, "invalid_filter"),
        ("team_id", False, 422, "invalid_filter"),
    ]
    for key, missing, status, code in cases:
        incompatible_id = ids.scopes[1] if key == "scope_id" else ids.teams[1]
        response = await factory_client.get("/api/v1/factory/work-items", params={
            key: incompatible_id, "owner_slot_id": 999999 if missing else ids.owners[0]})
        assert response.status_code == status and response.json()["detail"]["code"] == code


async def test_same_repository_retains_scope_and_attempt_identity(factory_client, factory_store):
    result = await get_ok(factory_client, "work-items", limit=100)
    assert {r["repository"]["scope_id"] for r in result["items"]} >= set(factory_store.ids.scopes[:2])
    repositories = await get_ok(factory_client, "repositories", team_id=factory_store.ids.teams[0])
    first = next(r for r in repositories["repositories"] if r["scope_id"] == factory_store.ids.scopes[0])
    assert first["overlap"] == {"state": "warning", "other_scope_ids": [factory_store.ids.scopes[1]]}
    async with factory_store.maker() as db:
        # Scope outside selected team stops colliding when its label differs.
        await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == factory_store.ids.scopes[1])
                         .values(dispatch_label="different"))
        await db.commit()
    changed = await get_ok(factory_client, f"repositories/{factory_store.ids.scopes[0]}")
    assert changed["repository"]["overlap"] == {"state": "none", "other_scope_ids": []}


async def test_paused_scope_is_distinct_from_active_collision(factory_client, factory_store):
    first, second = factory_store.ids.scopes[:2]
    team = factory_store.ids.teams[1]
    path = f"repositories/{first}"
    assert (await get_ok(factory_client, path))["repository"]["overlap"]["state"] == "warning"
    async with factory_store.maker() as db:
        await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == team).values(autonomy_enabled=False))
        await db.commit()
    assert (await get_ok(factory_client, path))["repository"]["overlap"]["state"] == "none"
    async with factory_store.maker() as db:
        await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == team).values(autonomy_enabled=True))
        await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == second).values(enabled=False))
        await db.commit()
    assert (await get_ok(factory_client, path))["repository"]["overlap"]["state"] == "none"


async def test_read_error_envelopes(factory_client, factory_store):
    ids = factory_store.ids
    cases = [
        ("work-items", {"limit": 0}, 422, "invalid_filter"),
        ("work-items", {"limit": 101}, 422, "invalid_filter"),
        ("work-items", {"team_id": -1}, 422, "invalid_filter"),
        ("work-items", {"scope_id": 2**64}, 422, "invalid_filter"),
        ("work-items", {"issue_number": 0}, 422, "invalid_filter"),
        ("work-items", {"issue_number": 2**63}, 422, "invalid_filter"),
        ("work-items", {"issue_number": "abc"}, 422, "invalid_filter"),
        ("work-items", {"provider": "made-up"}, 422, "invalid_filter"),
        ("work-items", {"category": "made-up"}, 422, "invalid_filter"),
        ("work-items", {"cursor": "!not-base64"}, 422, "invalid_cursor"),
        ("work-items", {"cursor": ""}, 422, "invalid_cursor"),
        ("overview", {"team_id": 99999}, 404, "resource_not_found"),
        ("overview", {"scope_id": 99999}, 404, "resource_not_found"),
        ("work-items/99999", {}, 404, "resource_not_found"),
        ("work-items/0", {}, 422, "invalid_filter"),
        ("repositories/99999", {}, 404, "resource_not_found"),
        ("repositories/not-a-number", {}, 422, "invalid_filter"),
        ("overview", {"team_id": ids.teams[0], "scope_id": ids.scopes[1]}, 422, "invalid_filter"),
    ]
    for path, params, status, code in cases:
        response = await factory_client.get("/api/v1/factory/" + path, params=params)
        assert response.status_code == status
        body = wire.FactoryErrorResponse.model_validate(response.json())
        assert body.detail.code == code
        assert body.detail.message


@pytest.mark.invariant
async def test_cursor_validation_and_filter_binding(factory_client):
    encoded = (await get_ok(factory_client, "work-items", limit=1))["next_cursor"]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    faults = {
        "version": {"v": 2},
        "id": {"id": True},
        "timestamp": {"updated_at": "2026-09-30T12:00:00"},
        "filters": {"filters": json.loads(raw)["filters"] | {"category": "active"}},
        "kind": {"kind": "repositories"},
        "extra": {"private": PRIVATE},
    }
    for field, overrides in faults.items():
        value = json.loads(raw) | overrides
        cursor = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
        response = await factory_client.get("/api/v1/factory/work-items", params={"cursor": cursor})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_cursor"
        assert PRIVATE not in response.text
    response = await factory_client.get("/api/v1/factory/work-items", params={
        "category": "active", "cursor": encoded})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_cursor"


async def test_mutation_updates_move_record_without_snapshot_promise(factory_client, factory_store):
    first = await get_ok(factory_client, "work-items", limit=2)
    moving = factory_store.ids.items[0]
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == moving)
                         .values(updated_at=NOW.replace(tzinfo=None) + timedelta(seconds=1)))
        await db.commit()
    second = await get_ok(factory_client, "work-items", limit=100, cursor=first["next_cursor"])
    assert moving not in {r["item"]["id"] for r in second["items"]}
    refreshed = await get_ok(factory_client, "work-items", limit=1)
    assert refreshed["items"][0]["item"]["id"] == moving


async def test_repositories_cursor_paginates_scopes(factory_client, factory_store):
    first = await get_ok(factory_client, "repositories", limit=1)
    second = await get_ok(factory_client, "repositories", limit=100, cursor=first["next_cursor"])
    assert first["total"] == second["total"] == 3
    assert [r["scope_id"] for r in first["repositories"] + second["repositories"]] == sorted(factory_store.ids.scopes, reverse=True)
    assert not second["has_more"] and second["next_cursor"] is None


@pytest.mark.invariant
async def test_redaction_list_detail_overview_and_repository(factory_client, factory_store):
    paths = ("work-items", "overview", "repositories",
             f"work-items/{factory_store.ids.by_status['escalated']}", f"repositories/{factory_store.ids.scopes[0]}")
    for path in paths:
        response = await factory_client.get("/api/v1/factory/" + path)
        assert response.status_code == 200, response.text
        assert PRIVATE not in response.text
    result = await get_ok(factory_client, f"work-items/{factory_store.ids.by_status['escalated']}")
    item = result["work_item"]
    assert set(item["item"]) == set(wire.SafeWorkItem.model_fields) - OPTIONAL_WORK_ITEM_FIELDS
    assert set(item["team"]) == set(wire.TeamReference.model_fields)
    assert "parent_issue_url" not in item["item"]
    assert "outcome" not in item["item"]
    assert item["category"] == "attention"
    assert item["waiting"]["reason_code"] == "abandoned_by_operator"
    assert item["item"]["active_scope_status"] == "active"
    assert item["workspace"] == {"id": factory_store.ids.workspace, "state": "leased"}
    assert not any(k in json.dumps(item) for k in ("dispatch_nonce", "workspace_path", "active_scope_summary", "allowed_commands"))


@pytest.mark.invariant
async def test_last_verified_sha_only_for_displayed_pr_and_not_diagnostic(factory_client, factory_store, expire_shared_reads):
    item_id = factory_store.ids.by_status["merged"]
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(last_verified_sha="a" * 40))
        await db.commit()
    result = await get_ok(factory_client, f"work-items/{item_id}")
    assert result["work_item"]["item"]["last_verified_sha"] is None
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(pr_number=22))
        await db.commit()
    expire_shared_reads()
    result = await get_ok(factory_client, f"work-items/{item_id}")
    assert result["work_item"]["item"]["last_verified_sha"] == "a" * 40
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id).values(attempt_phase="diagnostic"))
        await db.commit()
    expire_shared_reads()
    result = await get_ok(factory_client, f"work-items/{item_id}")
    assert result["work_item"]["item"]["last_verified_sha"] is None


@pytest.mark.invariant
async def test_unknown_private_reason_is_generic_and_finished_is_tracking_only(factory_client, factory_store):
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == factory_store.ids.by_status["failed"])
                         .values(escalation_reason=PRIVATE))
        await db.commit()
    failed = await get_ok(factory_client, f"work-items/{factory_store.ids.by_status['failed']}")
    assert failed["work_item"]["waiting"]["reason_code"] == "attempt_escalated"  # #1181: a fixed, generic code
    assert PRIVATE not in json.dumps(failed)
    completed = await get_ok(factory_client, f"work-items/{factory_store.ids.by_status['completed']}")
    assert completed["work_item"]["category"] == "finished"
    assert "delivery_outcome" not in json.dumps(completed)


async def test_projection_failure_is_not_zero_data(factory_client, monkeypatch):
    monkeypatch.setattr(projection, "counts", AsyncMock(side_effect=RuntimeError(PRIVATE)))
    response = await factory_client.get("/api/v1/factory/overview")
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "projection_failed"
    assert PRIVATE not in response.text and "counts" not in response.json()


async def test_sql_query_count_bounded_between_one_and_hundred_rows(factory_client, factory_store, record_property):
    measured = []
    for limit in (1, 100):
        factory_store.statements.clear()
        response = await get_ok(factory_client, "work-items", limit=limit)
        assert len(response["items"]) == limit
        measured.append(len(factory_store.statements))
    # Only the hundred-row fixture page has pending items with owner queues (one read) and cancelled items,
    # whose deferral is read in one query (#1937). Neither read grows with the number of rows. A page with verifying
    # items also reads their check watches and head reviews in one query each (#2140). Every page reads who may see
    # which repository, the decisions and the holds, in as many queries for one row as for a hundred (#2709). So are the
    # two reads for #2707: the unfinished items with their marks, and what each campaign selects.
    assert measured[1] == measured[0] + 4
    assert measured[1] <= 25  # sign-in adds the caller's session and the repository scopes
    record_property("query_counts_one_hundred", measured)


async def test_empty_owner_queue_projections_skip_empty_set_joins(factory_client, factory_store):
    factory_store.statements.clear()
    async with factory_store.maker() as db:
        assert await projection._owner_queue_positions(db, []) == {}
        assert await projection._owner_queue_positions(db, {None}) == {}
        empty_slot_reads = len(factory_store.statements)
        owners = factory_store.ids.owners
        ranks = await projection._owner_queue_positions(db, owners)
        assert ranks and await projection._owner_queue_positions(db, [None, *owners]) == ranks

    factory_store.statements.clear()
    page = await get_ok(factory_client, "work-items", owner_slot_id=factory_store.ids.leaders[0], category="queued")
    assert page["items"] == [] and page["total"] == page["counts"]["queued"] == 0
    assert not page["has_more"] and page["next_cursor"] is None
    empty_page_joins = sum(
        "github_work_items.id IN" in statement and "WHERE 1!=1" in statement
        for statement in factory_store.statements
    )
    assert (empty_slot_reads, empty_page_joins) == (0, 0)


async def test_factory_gets_do_not_write_or_call_runtime_mutations(factory_client, factory_store, monkeypatch):
    from app.services.agent_mail_service import agent_mail_service
    from app.services.agent_bridge import discovery
    from app.services.github_client import GithubClient
    from app.services.github_dispatch_service import github_dispatch_service
    def forbidden(*args, **kwargs):
        raise AssertionError("live boundary called by factory read")
    monkeypatch.setattr(GithubClient, "_client", forbidden)
    monkeypatch.setattr(discovery, "discover_agent_sessions", forbidden)
    monkeypatch.setattr(discovery, "capture_pane_preview", forbidden)
    for provider in projection.get_providers():
        # Patch the class. Undoing a patch of the shared instance leaves an instance attribute there, which
        # hides every later class patch in the same process (#2781).
        monkeypatch.setattr(type(provider), "get_status", forbidden)
        monkeypatch.setattr(type(provider), "get_version", forbidden)
        monkeypatch.setattr(type(provider), "build_spawn_command", forbidden)
    for name in ("send_message", "register_session"):
        monkeypatch.setattr(agent_mail_service, name, AsyncMock(side_effect=forbidden))
    monkeypatch.setattr(github_dispatch_service, "prepare_attempt", AsyncMock(side_effect=forbidden))
    scheduler = projection.github_dispatch_scheduler
    for name in ("start", "sync_jobs", "run_repo_once"):
        monkeypatch.setattr(scheduler, name, AsyncMock(side_effect=AssertionError("mutation called")))
    async with factory_store.maker() as db:
        before = {table.name: (await db.execute(select(table))).all() for table in Base.metadata.tables.values()}
    factory_store.statements.clear()
    for path in ("overview", "work-items", "repositories", f"work-items/{factory_store.ids.items[1]}",
                 f"repositories/{factory_store.ids.scopes[0]}"):
        await get_ok(factory_client, path)
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER"))
                   for s in factory_store.statements)
    # The PRAGMA asks whether a database of v4.6 has the table of repository names.
    assert all(s.lstrip().upper().startswith(("SELECT", "BEGIN", 'PRAGMA MAIN.TABLE_INFO("GITHUB_REPOSITORY_NAMES")'))
               for s in factory_store.statements)
    async with factory_store.maker() as db:
        after = {table.name: (await db.execute(select(table))).all() for table in Base.metadata.tables.values()}
    assert after == before


async def test_dispatch_pause_blocks_intake_but_preserves_poll_freshness(factory_client, factory_store):
    team_id = factory_store.ids.teams[0]
    scope_id = factory_store.ids.scopes[0]
    before = (await get_ok(factory_client, f"repositories/{scope_id}"))["repository"]
    async with factory_store.maker() as db:
        await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == team_id).values(dispatch_paused=True))
        await db.commit()
    paused = (await get_ok(factory_client, f"repositories/{scope_id}"))["repository"]
    assert paused["configured_enabled"] and paused["intake"]["state"] == "blocked"
    assert paused["intake"]["reason_code"] == "dispatch_paused"
    assert paused["poll"]["freshness"] == before["poll"]["freshness"] != "suspended"
    summary = (await get_ok(factory_client, "overview", scope_id=scope_id))["automation"]
    assert summary["enabled_scopes"] == summary["intake_blocked_scopes"] == 1
    assert summary["intake_eligible_scopes"] == summary["stale_scopes"] == summary["never_polled_scopes"] == 0
