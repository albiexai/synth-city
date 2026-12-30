"""Campaign data counts stored work and a fixed GitHub backlog."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.database import AgentTeamSlot, GithubRepositoryName, GithubWorkItem, TeamGithubScope
from app.services import campaign_reading_service as readings
from app.services import campaign_record_service as campaigns
from app.services import factory_audit_service as audit
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.campaign_reading_job import CampaignReadingJob
from tests.agent_teams.test_agent_team_summary import Attention, seed, service


START = datetime(2026, 10, 12, 12, 0)


class Backlog:
    def __init__(self, issues, *, unavailable=False):
        self.issues = issues
        self.unavailable = unavailable
        self.calls = []

    async def get_issue(self, owner, repo, number):
        self.calls.append(("issue", owner, repo, number))
        if self.unavailable:
            raise OSError("GitHub unavailable")
        return {"number": number, "milestone": {"number": 7, "title": "Campaign"}}

    async def list_milestone_issues(self, owner, repo, milestone):
        self.calls.append(("issues", owner, repo, milestone))
        if self.unavailable:
            raise OSError("GitHub unavailable")
        return self.issues

    async def list_milestones(self, owner, repo):
        self.calls.append(("milestones", owner, repo))
        return [{"number": 7, "title": "Campaign"}]

    async def label_exists(self, owner, repo, label):
        return True

    async def list_label_issues(self, owner, repo, label):
        return [entry for entry in self.issues if {"name": label} in entry["labels"]]


def issue(number, title, *labels):
    return {"number": number, "title": title, "state": "open",
            "labels": [{"name": label} for label in labels]}


async def fixed_campaign(db, monkeypatch, statuses=("merged", "dispatched", "pending")):
    team, scope, items = await seed(db, statuses)
    scope.base_ref = "origin/release/v3.1"
    slot = await db.scalar(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == team.id))
    slot.display_name = "B1 Backend implementer"
    slot.area_labels = ["area:backend"]
    for index, item in enumerate(items, 1):
        item.issue_title = f"Work {index}"
        item.dispatch_base_ref = scope.base_ref
        if item.dispatch_status == "merged":
            item.auto_merged_at = START + timedelta(minutes=index)
    await db.commit()
    summary, _ = service(monkeypatch)
    return team, scope, items, summary


async def store_readings(db, client, *, at=None, every_scope=True):
    """One round of the reading job. Tests of the consumers of its stored readings share it."""
    reader = CampaignReadingJob(every_scope=every_scope, **({"clock": lambda: at} if at else {}))
    await reader.poll_once(client=client, sessions=async_sessionmaker(db.bind, expire_on_commit=False))


async def observe_backlog(db, scope, summary, client):
    await store_readings(db, client)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_campaign_counts_open_merged_issues_and_excludes_parent(db, monkeypatch):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch)
    client = Backlog([issue(1, "Done but open"), issue(2, "Active"), issue(3, "Admitted"),
                      issue(4, "Backend work", "area:backend"), issue(5, "Other work", "area:unknown"),
                      issue(506, "Parent campaign", "area:backend")])
    await observe_backlog(db, scope, summary, client)
    result = await summary.summary(db, team.id)
    campaign = result.campaign
    assert campaign.backlog_state == "available"
    assert campaign.done_count == 1
    assert campaign.latest_done[0].title == "Work 1"
    assert campaign.latest_done[0].merged_at == (START + timedelta(minutes=1)).replace(tzinfo=timezone.utc)
    assert campaign.under_way_count == 1
    assert campaign.under_way[0].owner_short_name == "B1"
    assert campaign.under_way[0].state_phrase == "building it"
    assert campaign.queued_count == 1
    assert campaign.not_started_count == 2
    assert {group.area: group.count for group in campaign.not_started_groups} == {"area:backend": 1, "Other": 1}
    payload = campaign.model_dump_json()
    assert "2026-10-12T12:01:00Z" in payload
    assert "Parent campaign" not in payload
    assert "private-" not in payload and "work_item_id" not in payload
    states = (await db.scalars(select(GithubWorkItem.dispatch_status).order_by(GithubWorkItem.id))).all()
    assert states == ["merged", "dispatched", "pending"]
    assert await db.scalar(select(GithubWorkItem.auto_merged_at).where(
        GithubWorkItem.issue_number == 1)) == START + timedelta(minutes=1)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_unreadable_backlog_keeps_deck_counts_and_unknown_not_started(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    await observe_backlog(db, scope, summary, Backlog([], unavailable=True))
    result = await summary.summary(db, team.id)
    assert result.campaign.backlog_state == "backlog unavailable"
    assert result.campaign.done_count == 1
    assert result.campaign.under_way_count == 1
    assert result.campaign.queued_count == 1
    assert result.campaign.not_started_count is None
    assert result.campaign.not_started_groups == []


@pytest.mark.asyncio
async def test_two_campaign_selectors_partition_one_milestone(db, monkeypatch):
    core, core_scope, _, summary = await fixed_campaign(db, monkeypatch, ("merged", "merged"))
    clients, clients_scope, (client_delivery,) = await seed(db, ("merged",))
    client_delivery.issue_number = 2
    client_delivery.issue_url = "https://github.com/example/repo/issues/2"
    client_delivery.auto_merged_at = START + timedelta(minutes=2)
    await db.commit()
    actor = audit.derive_actor(actor_kind="operator")
    core_campaign = await campaigns.start(db, core.id, "milestone:Campaign", started_at=START, actor=actor)
    await campaigns.start(db, clients.id, "label:clients", started_at=START, actor=actor)
    github = Backlog([
        {**issue(1, "Core delivered"), "state": "closed"},
        {**issue(2, "Client delivered", "clients"), "state": "closed"},
        issue(3, "Core open"),
        issue(4, "Client open", "clients"),
        {**issue(5, "Core closed"), "state": "closed"},
        {**issue(6, "Client closed", "clients"), "state": "closed"},
    ])
    await observe_backlog(db, core_scope, summary, github)
    baseline = (await summary.summary(db, core.id)).campaign
    assert (baseline.in_scope_count, baseline.done_count, baseline.not_started_count,
            baseline.closed_without_delivery_count) == (4, 2, 2, 2)

    await campaigns.adjust_selector(db, core_campaign.id, selector="milestone:Campaign -label:clients",
                                    expected_selector="milestone:Campaign", actor=actor)
    current = (await summary.summary(db, core.id)).campaign
    assert current.in_scope_count is None
    await observe_backlog(db, core_scope, summary, github)
    await observe_backlog(db, clients_scope, summary, github)
    core_counts = (await summary.summary(db, core.id)).campaign
    clients_counts = (await summary.summary(db, clients.id)).campaign
    assert core_counts.selector == "milestone:Campaign -label:clients"
    assert clients_counts.selector == "label:clients"
    for counts in (core_counts, clients_counts):
        assert (counts.in_scope_count, counts.done_count, counts.not_started_count,
                counts.closed_without_delivery_count) == (2, 1, 1, 1)
    assert core_counts.in_scope_count + clients_counts.in_scope_count == baseline.in_scope_count


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_campaign_returns_latest_three_merges(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch, ("merged",) * 4)
    await observe_backlog(db, scope, summary, Backlog([issue(n, f"Work {n}") for n in range(1, 5)]))
    result = await summary.summary(db, team.id)
    assert result.campaign.done_count == 4
    assert [item.title for item in result.campaign.latest_done] == ["Work 4", "Work 3", "Work 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title,available", [("Campaign", True), ("No match", False)])
@pytest.mark.invariant
async def test_explicit_milestone_uses_exact_title(db, monkeypatch, title, available):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    team.backlog_milestone = title
    await db.commit()
    client = Backlog([issue(4, "Not started")])
    await observe_backlog(db, scope, summary, client)
    result = await summary.summary(db, team.id)
    assert result.campaign.backlog_state == ("available" if available else "backlog unavailable")
    assert ("milestones", "example", "repo") in client.calls
    assert not any(call[0] == "issue" for call in client.calls)
    assert result.campaign.not_started_count == (1 if available else None)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_backlog_configuration_change_hides_the_stored_reading(db, monkeypatch):
    team, _, _, summary = await fixed_campaign(db, monkeypatch)
    team_id = team.id
    client = Backlog([issue(4, "Not started")])
    await store_readings(db, client)
    assert (await summary.summary(db, team_id)).campaign.not_started_count == 1
    team = await db.get(type(team), team_id)
    team.backlog_milestone = "No match"
    await db.commit()
    assert (await summary.summary(db, team_id)).campaign.backlog_state == "backlog unavailable"
    await store_readings(db, client)
    assert (await summary.summary(db, team_id)).campaign.backlog_state == "backlog unavailable"


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_old_reading_is_used_and_marked(db, monkeypatch):
    team, _, _, summary = await fixed_campaign(db, monkeypatch)
    team_id, read_at = team.id, START.replace(tzinfo=timezone.utc)
    now = [read_at]
    summary.campaign = AgentTeamCampaignService(interval_seconds=60, wall_clock=lambda: now[0])
    await store_readings(db, Backlog([issue(4, "Not started")]), at=read_at)
    # A later attempt fails: the last complete reading and its time stay.
    await store_readings(db, Backlog([], unavailable=True), at=read_at + timedelta(hours=1))

    for age, stale in ((180, False), (181, True), (86400, True)):
        now[0] = read_at + timedelta(seconds=age)
        campaign = (await summary.summary(db, team_id)).campaign
        assert (campaign.backlog_state, campaign.not_started_count) == ("available", 1)
        assert (campaign.backlog_observed_at, campaign.backlog_stale) == (read_at, stale)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_other_branch_merge_is_done_and_disclosed_and_parent_is_never_counted(db, monkeypatch):
    # #1106: one definition of done in every view. A merge into another branch is done, and it stays visible.
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("merged", "merged", "pending"))
    items[0].dispatch_base_ref = "origin/another-branch"
    items[2].issue_number = 506
    await db.commit()
    await observe_backlog(db, scope, summary, Backlog([issue(1, "Other branch"), issue(2, "Done"), issue(506, "Parent")]))
    result = await summary.summary(db, team.id)
    assert result.campaign.done_count == 2
    assert result.campaign.done_on_other_branch_count == 1
    assert result.campaign.queued_count == 0
    assert result.campaign.not_started_count == 0


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_merge_without_a_recorded_base_is_done_but_not_claimed_as_another_branch(db, monkeypatch):
    # dispatch_base_ref was added without a backfill, so historical merged rows can have none. Such a row is done,
    # and only a recorded base that differs is evidence of another branch (V1 review 5945503487).
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("merged", "completed", "merged"))
    items[0].dispatch_base_ref = None
    items[2].dispatch_base_ref = "origin/known-other"
    await db.commit()
    await observe_backlog(db, scope, summary, Backlog([issue(1, "No base"), issue(2, "Completed"), issue(3, "Other")]))
    result = await summary.summary(db, team.id)
    assert result.campaign.done_count == 3
    assert result.campaign.done_on_other_branch_count == 1


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_completed_item_counts_as_done(db, monkeypatch):
    # #1106 (U9): deck-website-plan's completed item was in no campaign bucket.
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("completed", "merged", "pending"))
    await observe_backlog(db, scope, summary, Backlog([issue(1, "Completed"), issue(2, "Merged"), issue(3, "Queued")]))
    result = await summary.summary(db, team.id)
    assert result.campaign.done_count == 2 and result.campaign.done_on_other_branch_count == 0
    assert {row.title for row in result.campaign.latest_done} == {"Work 1", "Work 2"}
    assert result.campaign.queued_count == 1


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_under_way_phrases_and_planned_decisions_are_plain(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch,
        ("dispatched", "verifying", "ready_for_review", "awaiting_human_review", "escalated"))
    team.planned_decisions = [{"text": "Decide promotion.", "state": "later"},
                              {"text": "Choose the trial.", "state": "now"},
                              {"text": "Approve the plan.", "state": "done"}]
    await db.commit()
    await observe_backlog(db, scope, summary, Backlog([issue(n, f"Work {n}") for n in range(1, 6)]))
    result = await summary.summary(db, team.id)
    # #1129 (U27): the escalated item needs attention; it is not under way.
    assert (result.campaign.under_way_count, result.campaign.attention_count) == (4, 1)
    assert [item.state_phrase for item in result.campaign.under_way] == [
        "building it", "waiting for checks", "reviewing it", "waiting for you"]
    assert [(item.text, item.state) for item in result.campaign.decisions_ahead] == [
        ("Decide promotion.", "later"), ("Choose the trial.", "now"), ("Approve the plan.", "done")]
    assert "dispatched" not in result.campaign.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_escalated_and_failed_items_need_attention_and_every_item_has_one_bucket(db, monkeypatch):
    # #1129 (U27): escalated was counted as under way and failed in no bucket at all.
    statuses = ("merged", "dispatched", "escalated", "failed", "pending")
    team, scope, _, summary = await fixed_campaign(db, monkeypatch, statuses)
    await observe_backlog(db, scope, summary, Backlog([issue(n, f"Work {n}") for n in range(1, 6)]))
    c = (await summary.summary(db, team.id)).campaign
    assert (c.done_count, c.under_way_count, c.attention_count, c.queued_count) == (1, 1, 2, 1)
    assert c.done_count + c.under_way_count + c.attention_count + c.queued_count == len(statuses)
    assert [item.state_phrase for item in c.under_way] == ["building it"]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_current_human_decisions_preserve_missing_action_details(db, monkeypatch):
    team, _, _ = await seed(db, ())
    class HumanActions(Attention):
        async def summary(self, db, preset_id):
            value = await super().summary(db, preset_id)
            value["actions"] = [
                {"scope_id": 1, "issue_number": 1, "kind": "scope_clarification",
                 "state": state, "source": "leader", "assessment_current": current,
                 "private_prompt": "private-human-action"}
                for state, current in [("requested", True), ("context_pending", True),
                                       ("historical", False), ("resolved", True)]]
            return value
    summary, _ = service(monkeypatch, attention=HumanActions())
    result = await summary.summary(db, team.id)
    assert [(decision.text, decision.state) for decision in result.campaign.decisions_ahead] == [
        ("Clarify the work scope.", "now"), ("Complete the action details.", "now")]
    assert "private-" not in result.campaign.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_empty_milestone_field_uses_parent_milestone(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    from app.models.schemas import AgentTeamPresetUpdate
    team.backlog_milestone = AgentTeamPresetUpdate(backlog_milestone="  ").backlog_milestone
    await db.commit()
    client = Backlog([issue(4, "Not started")])
    await observe_backlog(db, scope, summary, client)
    result = await summary.summary(db, team.id)
    assert result.campaign.not_started_count == 1
    assert client.calls == [("issue", "example", "repo", 506), ("issues", "example", "repo", 7)]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_priority_queue_order_is_visible_without_milestone_backlog(db, monkeypatch):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("pending",) * 3)
    for item, number, priority in zip(items, (790, 789, 788), (2, 1, None)):
        item.issue_number, item.issue_title = number, f"Work {number}"
        item.dispatch_priority = priority
    await db.commit()
    result = await summary.summary(db, team.id)
    assert result.campaign.backlog_state == "backlog unavailable"
    assert [item.title for item in result.campaign.queued] == ["Work 790", "Work 789", "Work 788"]
    queued = result.campaign.dispatch_order
    assert [item.title for item in queued] == ["Work 789", "Work 790", "Work 788"]
    assert [(item.issue_number, item.priority, item.dispatch_position) for item in queued] == [
        (789, 1, 1), (790, 2, 2), (788, None, 3)]
    assert all(item.scope_id == scope.id and item.repository == "example/repo" for item in queued)
    public = result.campaign.model_dump_json()
    for private in ("private-nonce", "lease_token", "/private", "launch_options"):
        assert private not in public


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_priority_order_includes_ready_work_outside_campaign_milestone(db, monkeypatch):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("pending", "pending"))
    items[0].dispatch_priority = 3
    items[1].dispatch_priority = 1
    await db.commit()
    await observe_backlog(db, scope, summary, Backlog([issue(1, "In milestone")]))
    result = await summary.summary(db, team.id)
    assert result.campaign.backlog_state == "available"
    assert result.campaign.queued_count == 1
    assert [item.title for item in result.campaign.queued] == ["Work 1"]
    assert [(item.issue_number, item.dispatch_position) for item in result.campaign.dispatch_order] == [(2, 1), (1, 2)]


@pytest.mark.asyncio
async def test_priority_ranks_are_per_scope_with_oldest_issue_ties(db, monkeypatch):
    from app.models.database import TeamGithubScope
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("pending", "pending"))
    other = TeamGithubScope(preset_id=team.id, repo_owner="other", repo_name="repo", repo_path="/private/other")
    db.add(other)
    await db.flush()
    items[0].issue_number = 8
    items[1].issue_number = 7
    items[0].dispatch_priority = items[1].dispatch_priority = 2
    db.add(GithubWorkItem(scope_id=other.id, issue_number=1, issue_title="Other scope", issue_url="url",
        github_updated_at=datetime.utcnow(), dispatch_status="pending", dispatch_priority=1))
    await db.commit()
    result = await summary.summary(db, team.id)
    assert [(item.repository, item.issue_number, item.dispatch_position) for item in result.campaign.dispatch_order] == [
        ("example/repo", 7, 1), ("example/repo", 8, 2), ("other/repo", 1, 1)]


# #1415: the summary carries the team's recorded campaign status, so Overview never infers "finished" from counts
async def _record_campaigns(db, team_id, statuses, *, key=None):
    from app.models.database import Campaign
    from app.services import factory_audit_service as audit

    key = key or await audit.context_key_for(db, "team", team_id)
    for index, status in enumerate(statuses):
        db.add(Campaign(team_context_key=key, preset_id=team_id, selector="milestone:Campaign", status=status,
                        started_at=START + timedelta(days=index), created_at=START + timedelta(days=index)))
    await db.commit()


@pytest.mark.asyncio
# No record, two finishes, and a finish then a new active campaign are asserted with the same setup by
# test_the_summary_counts_every_recorded_finish, which also checks the finished count.
@pytest.mark.parametrize(("statuses", "expected"), [
    (("active",), "active"), (("finishing",), "finishing"), (("finished",), "finished"),
], ids=["active", "finishing", "finished"])
@pytest.mark.invariant
async def test_the_summary_reports_the_recorded_campaign_status(db, monkeypatch, statuses, expected):
    team, _scope, _items, summary = await fixed_campaign(db, monkeypatch)
    await _record_campaigns(db, team.id, statuses)
    assert (await summary.summary(db, team.id)).campaign.campaign_status == expected


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_another_team_lifetimes_campaign_is_not_this_teams_status(db, monkeypatch):
    from app.services import factory_audit_service as audit

    team, _scope, _items, summary = await fixed_campaign(db, monkeypatch)
    await audit.context_key_for(db, "team", team.id)  # the team's current lifetime exists, with no campaign of its own
    await _record_campaigns(db, team.id, ("active",), key="team:an-earlier-lifetime")
    assert (await summary.summary(db, team.id)).campaign.campaign_status is None


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_team_outside_the_filter_reports_no_campaign_status(db, monkeypatch):
    """A team the filter excludes has no campaign to show, so its open campaign mustn't bring its card back."""
    team, _scope, _items, summary = await fixed_campaign(db, monkeypatch)
    await _record_campaigns(db, team.id, ("active",))
    assert (await summary.summary(db, team.id, provider="no-such-harness")).campaign.campaign_status is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("statuses", "status", "finished"), [
    ((), None, 0), (("finished", "finished"), "finished", 2), (("finished", "active"), "active", 1),
    (("finished", "finished", "finishing"), "finishing", 2),
], ids=["none", "two_finishes", "finish_then_new_active", "two_finishes_then_finishing"])
@pytest.mark.invariant
async def test_the_summary_counts_every_recorded_finish(db, monkeypatch, statuses, status, finished):
    """The history line counts finished campaigns, not teams: a new campaign never hides an earlier finish (V1)."""
    team, _scope, _items, summary = await fixed_campaign(db, monkeypatch)
    await _record_campaigns(db, team.id, statuses)
    campaign = (await summary.summary(db, team.id)).campaign
    assert (campaign.campaign_status, campaign.finished_campaign_count) == (status, finished)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_finishes_of_another_lifetime_or_outside_the_filter_are_not_counted(db, monkeypatch):
    from app.services import factory_audit_service as audit

    team, _scope, _items, summary = await fixed_campaign(db, monkeypatch)
    await audit.context_key_for(db, "team", team.id)
    await _record_campaigns(db, team.id, ("finished",), key="team:an-earlier-lifetime")
    assert (await summary.summary(db, team.id)).campaign.finished_campaign_count == 0
    await _record_campaigns(db, team.id, ("finished",))
    assert (await summary.summary(db, team.id)).campaign.finished_campaign_count == 1
    assert (await summary.summary(db, team.id, provider="no-such-harness")).campaign.finished_campaign_count == 0


READ_AT = START.replace(tzinfo=timezone.utc)


async def stored(db, scope_id, numbers=(), *, at=READ_AT, closed=(), outcome="complete", missing=None):
    """One ended attempt of one repository, as the reading job stores it."""
    [target] = await readings.current_targets(db, [scope_id])
    issues = None if outcome != "complete" else tuple(readings.StoredIssue(
        n, f"Issue {n}", "closed" if n in closed else "open", None, (), None, None) for n in numbers)
    await readings.store_result(db, target, readings.ReadingResult(outcome, issues, missing), started_at=at)


def five(counts):
    return (counts.done, counts.under_way, counts.attention, counts.held_or_queued, counts.not_started, counts.total)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_one_unread_repository_is_named_and_the_known_groups_stay(db, monkeypatch):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("merged", "dispatched", "pending", "escalated", "escalated"))
    team.backlog_milestone = "Campaign"
    items[3].attention_disposition = {"kind": "waiting", "dependency_issue_number": 2}
    items[4].milestone_replaced_at = START  # a replaced row says nothing about its issue now
    other = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="other", repo_path="/private/other")
    db.add(other)
    await db.flush()
    db.add(GithubWorkItem(scope_id=other.id, issue_number=11, issue_title="Elsewhere", issue_url="https://x/11",
                          github_updated_at=START, dispatch_status="dispatched", dispatch_nonce="n11"))
    await db.commit()
    await stored(db, scope.id, range(1, 7))
    c = (await summary.summary(db, team.id)).campaign
    assert (c.backlog_state, c.backlog_note) == ("backlog unavailable", "partial")
    assert (c.in_scope_count, c.not_started_count, c.not_started_groups) == (None, None, [])
    assert five(c.counts) == (1, 1, 0, 2, 2, 6)  # the read repository only
    # The old counts also hold the other repository's work, and the marked item is in the queued group.
    assert (c.done_count, c.under_way_count, c.attention_count, c.queued_count) == (1, 2, 0, 2)
    assert [item.title for item in c.queued] == ["Work 3"]
    assert [item.issue_number for item in c.dispositions] == [4]
    assert [(r.repository, r.state, r.observed_at) for r in c.backlog_repositories] == [
        ("example/repo", "read", READ_AT), ("example/other", "unread", None)]
    assert c.backlog_observed_at == READ_AT


@pytest.mark.asyncio
async def test_unmatched_delivery_gives_a_number_beside_the_total(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    team.backlog_milestone = "Campaign"
    await audit.record_event(  # a delivery that names no issue
        db, event_kind="delivery_evidence", source="test", occurred_at=START, team_preset_id=team.id,
        actor=audit.derive_actor(actor_kind="operator"), delivery_outcome="delivered", action_outcome="applied")
    await db.commit()
    await stored(db, scope.id, (1, 2, 3, 9), closed=(9,))
    c = (await summary.summary(db, team.id)).campaign
    assert (c.backlog_state, c.backlog_note, c.uncertain_closed_count) == ("available", None, 1)
    assert (c.in_scope_count, c.counts.total, c.not_started_count, c.closed_without_delivery_count) == (3, 3, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("number, done", [(7, 1), (8, 0)])
async def test_a_delivery_before_a_rename_is_done_on_the_overview(db, monkeypatch, number, done):
    """#3285: only the event is left, and it has the earlier name."""
    team, scope, _, summary = await fixed_campaign(db, monkeypatch, ())
    team.backlog_milestone = "Campaign"
    db.add_all(GithubRepositoryName(name=name, repository_id=known, checked_at=START)
               for name, known in (("example/repo", 7), ("example/old", number)))
    await audit.record_event(
        db, event_kind="delivery_evidence", source="test", occurred_at=READ_AT, fact_time=START, team_preset_id=team.id,
        fact_source="github_pull_request_merged", actor=audit.derive_actor(actor_kind="operator"),
        delivery_outcome="delivered", action_outcome="applied", context_snapshot={
            "repo_owner": "example", "repo_name": "old", "issue_number": 9, "artifact": "example/old/pull/12"})
    await db.commit()
    await stored(db, scope.id, (3, 9), closed=(9,))
    c = (await summary.summary(db, team.id)).campaign
    assert (c.done_count, c.closed_without_delivery_count, c.counts.done) == (done, 1 - done, done)
    assert [(entry.title, entry.merged_at.replace(tzinfo=None)) for entry in c.latest_done] == [("Issue 9", START)] * done


@pytest.mark.asyncio
async def test_old_reading_keeps_the_count_and_live_merges_move_it(db, monkeypatch):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch)
    team.backlog_milestone = "Campaign"
    await db.commit()
    summary.campaign = AgentTeamCampaignService(wall_clock=lambda: READ_AT + timedelta(days=1))
    await stored(db, scope.id, range(1, 5))
    before = (await summary.summary(db, team.id)).campaign
    assert five(before.counts) == (1, 1, 0, 1, 1, 4)
    items[1].dispatch_status, items[1].auto_merged_at = "merged", START + timedelta(hours=20)
    await db.commit()
    after = (await summary.summary(db, team.id)).campaign
    assert five(after.counts) == (2, 0, 0, 1, 1, 4)
    assert (after.backlog_state, after.backlog_stale, after.backlog_observed_at) == ("available", True, READ_AT)


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("outcome, back", [("deferred", True), ("superseded", False)])
async def test_returned_issue_is_counted_once(db, monkeypatch, outcome, back):
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("merged", "cancelled"))
    actor = audit.derive_actor(actor_kind="operator")
    campaign = await campaigns.start(db, team.id, "milestone:Campaign", started_at=START, actor=actor)
    await audit.record_event(
        db, event_kind="stopped_work_item_ended", source="test", occurred_at=START + timedelta(hours=1),
        actor=actor, item_id=items[1].id, action_outcome="applied",
        after_values={"dispatch_status": "cancelled", "outcome": outcome})
    await db.commit()

    async def totals():
        c = (await summary.summary(db, team.id)).campaign
        backlog = await summary.campaign.campaign_backlog(db, campaign, None)  # the Work page's source
        return c.counts.total, c.counts.not_started, ("example/repo", 2) in backlog

    items[1].dispatch_status = "dispatched"
    await db.commit()
    assert (await summary.summary(db, team.id)).campaign.under_way_count == 0  # it left; no reading says otherwise
    items[1].dispatch_status = "cancelled"
    await db.commit()
    await stored(db, scope.id, (1, 2), at=READ_AT)  # read before the issue left
    assert await totals() == (1, 0, False)
    await stored(db, scope.id, (1, 2), at=READ_AT + timedelta(hours=2))
    assert await totals() == ((2, 1, True) if back else (1, 0, False))


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_note_reading_then_no_scope(db, monkeypatch):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)

    async def read():
        c = (await summary.summary(db, team.id)).campaign
        return c.backlog_note, c.counts, [r.state for r in c.backlog_repositories], c.under_way_count

    assert await read() == ("reading", None, ["unread"], 1)  # the parent issue is something to select
    await stored(db, scope.id, outcome="failed")
    assert await read() == ("failed", None, ["unread"], 1)
    team.parent_issue_url = "https://github.com/example/elsewhere/issues/506"
    await db.commit()
    assert await read() == ("no_scope", None, ["unread"], 1)
    team.parent_issue_url = None
    await db.commit()
    assert await read() == ("no_scope", None, ["unread"], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, missing", [("not_found", "milestone 'Campaign'"), ("too_large", None)])
async def test_missing_milestone_with_an_old_reading_keeps_the_count(db, monkeypatch, outcome, missing):
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    team.backlog_milestone = "Campaign"
    await db.commit()
    await stored(db, scope.id, range(1, 5))
    await stored(db, scope.id, at=READ_AT + timedelta(minutes=1), outcome=outcome, missing=missing)
    c = (await summary.summary(db, team.id)).campaign
    assert (c.backlog_state, c.backlog_note, c.in_scope_count) == ("available", outcome, 4)
    [repository] = c.backlog_repositories
    assert (repository.state, repository.missing, repository.observed_at) == (outcome, missing, READ_AT)


DELIVERY_FIELDS = {"delivered_recent", "delivered_per_hour", "delivered_since_start"}


async def delivered_campaign(db, monkeypatch, times, *, now, started_at=None):
    """A campaign part whose items merged at the given times; issue n has pull 100 + n."""
    team, scope, items, summary = await fixed_campaign(db, monkeypatch, ("merged",) * len(times))
    for item, at in zip(items, times):
        item.auto_merged_at, item.pr_number = at, 100 + item.issue_number
    await db.commit()
    if started_at:
        await campaigns.start(db, team.id, "milestone:Campaign", started_at=started_at,
                              actor=audit.derive_actor(actor_kind="operator"))
        await db.commit()
    summary.campaign = AgentTeamCampaignService(wall_clock=lambda: now.replace(tzinfo=timezone.utc))
    return team, scope, items, summary


def recent(campaign):
    return [(row["issue_number"], row["pull_number"], row["merged_at"]) for row in campaign["delivered_recent"]]


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("started", [True, False])
async def test_deliveries_since_the_campaign_start(db, monkeypatch, started):
    # #2869: before, exactly at and after the start, and one with an unknown time. Without a start there is no count.
    second = timedelta(seconds=1)
    team, scope, _, summary = await delivered_campaign(
        db, monkeypatch, (START - second, START, START + second, None),
        now=START + timedelta(hours=2, minutes=5), started_at=START if started else None)
    campaign = (await summary.summary(db, team.id)).campaign.model_dump(mode="json")
    assert campaign["done_count"] == 4
    assert recent(campaign) == [(3, 103, "2026-10-12T12:00:01Z"), (2, 102, "2026-10-12T12:00:00Z"),
                                (1, 101, "2026-10-12T11:59:59Z"), (4, None, None)]
    assert campaign["delivered_recent"][0]["title"] == "Work 3"
    # Only hours that end after the start are listed.
    assert campaign["delivered_per_hour"] == {
        "until": "2026-10-12T14:00:00Z", "counts": [2, 0] if started else [0] * 9 + [1, 2, 0], "incomplete": True}
    assert campaign.get("delivered_since_start") == ({"count": 2, "incomplete": True} if started else None)
    outside = (await summary.summary(db, team.id, scope_id=scope.id + 1)).campaign.model_dump(mode="json")
    assert not DELIVERY_FIELDS & outside.keys()


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("started, counts", [(False, [1] + [0] * 10 + [2]), (True, [1])])
async def test_hourly_deliveries_cover_the_last_twelve_full_hours(db, monkeypatch, started, counts):
    until, second = START + timedelta(hours=12), timedelta(seconds=1)
    first = until - timedelta(hours=12)
    # A start inside an hour keeps that hour, without what was delivered before the start.
    start = until - timedelta(minutes=30) if started else None
    team, _, _, summary = await delivered_campaign(
        db, monkeypatch, (first - second, first, until - timedelta(minutes=31), until - second, until),
        now=until + timedelta(minutes=59), started_at=start)
    campaign = (await summary.summary(db, team.id)).campaign.model_dump(mode="json")
    assert campaign["delivered_per_hour"] == {"until": "2026-10-13T00:00:00Z", "counts": counts}
    assert campaign.get("delivered_since_start") == ({"count": 2, "incomplete": False} if started else None)


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize("merged, latest", [(1, (1, 9, "2026-10-12T15:00:00Z")), (4, (1, 101, "2026-10-12T16:00:00Z"))])
async def test_an_issue_counts_once_with_its_latest_delivery(db, monkeypatch, merged, latest):
    # Two pull requests for one issue. A delivery without a merge time never takes the time it was recorded.
    hour = timedelta(hours=1)
    team, scope, items, summary = await delivered_campaign(
        db, monkeypatch, (START + merged * hour, None), now=START + 6 * hour, started_at=START)
    items[1].dispatch_status = "completed"
    for item, pull, at in ((items[0], 9, START + 3 * hour), (items[0], 7, START + 2 * hour),
                           (items[0], 6, None), (items[1], 8, None)):
        await audit.record_delivery_fact(
            db, item_id=item.id, scope_id=scope.id, delivery_outcome="delivered", completion_kind="merged_code",
            fact_source="github_pull_request_merged", fact_time=at, artifact=f"example/repo/pull/{pull}")
    # An accepted design artifact is a delivery but no merge: with or without a merge, its time is no merge time.
    for item in items:
        await audit.record_delivery_fact(
            db, item_id=item.id, scope_id=scope.id, delivery_outcome="delivered",
            completion_kind="design_artifact_accepted", fact_source="operator_declaration",
            fact_time=START + 5 * hour, artifact="example/repo/pull/5")
    await db.commit()
    campaign = (await summary.summary(db, team.id)).campaign.model_dump(mode="json")
    assert campaign["done_count"] == 2
    assert recent(campaign) == [latest, (2, None, None)]
    assert sum(campaign["delivered_per_hour"]["counts"]) == 1
    assert campaign["delivered_since_start"] == {"count": 1, "incomplete": True}


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_recent_deliveries_stop_at_twenty(db, monkeypatch):
    times = tuple(START + timedelta(minutes=n) for n in range(22))
    team, _, _, summary = await delivered_campaign(db, monkeypatch, times, now=START + timedelta(hours=1))
    campaign = (await summary.summary(db, team.id)).campaign
    assert campaign.done_count == 22
    assert [row.issue_number for row in campaign.delivered_recent] == list(range(22, 2, -1))
    assert len(campaign.latest_done) == 3


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_no_github_request(db, monkeypatch):
    team, _, _, summary = await delivered_campaign(
        db, monkeypatch, (START,), now=START + timedelta(hours=1), started_at=START)
    sent = []

    async def refuse(*args, **kwargs):
        sent.append(args)
        raise OSError("no request is allowed")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    campaign = (await summary.summary(db, team.id)).campaign
    assert campaign.delivered_since_start.count == 1 and sent == []


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_the_delivery_fields_change_no_earlier_campaign_field(db, monkeypatch):
    # #2869: a released client reads the earlier names, types and values as before.
    team, scope, _, summary = await fixed_campaign(db, monkeypatch)
    team.backlog_milestone = "Campaign"
    team.planned_decisions = [{"text": "Decide promotion.", "state": "later"}]
    await db.commit()
    read_at = START.replace(tzinfo=timezone.utc)
    await campaigns.start(db, team.id, "milestone:Campaign", started_at=START,
                          actor=audit.derive_actor(actor_kind="operator"))
    await db.commit()
    summary.campaign = AgentTeamCampaignService(interval_seconds=60, wall_clock=lambda: read_at)
    await store_readings(db, Backlog([issue(n, f"Work {n}") for n in (1, 2, 3)]
                                     + [issue(4, "Not started", "area:backend")]), at=read_at)
    payload = (await summary.summary(db, team.id)).campaign.model_dump(mode="json")
    assert DELIVERY_FIELDS <= payload.keys()
    at = "2026-10-12T12:00:00Z"
    assert {key: value for key, value in payload.items() if key not in DELIVERY_FIELDS} == {
        "campaign_id": 1, "selector": "milestone:Campaign", "campaign_status": "active", "finished_campaign_count": 0,
        "backlog_state": "available", "backlog_observed_at": at, "backlog_stale": False,
        "done_count": 1, "in_scope_count": 4, "closed_without_delivery_count": 0, "done_on_other_branch_count": 0,
        "latest_done": [{"title": "Work 1", "merged_at": "2026-10-12T12:01:00Z"}],
        "under_way_count": 1,
        "under_way": [{"title": "Work 2", "owner_short_name": "B1", "state_phrase": "building it"}],
        "attention_count": 0, "queued_count": 1, "queued": [{"title": "Work 3"}],
        "dispatch_order": [{"title": "Work 3", "scope_id": scope.id, "repository": "example/repo", "issue_number": 3,
                            "priority": None, "dispatch_position": 1}],
        "not_started_count": 1, "not_started_groups": [{"area": "area:backend", "count": 1}],
        "decisions_ahead": [{"text": "Decide promotion.", "state": "later"}],
        "counts": {"done": 1, "under_way": 1, "attention": 0, "held_or_queued": 1, "not_started": 1, "total": 4},
        "backlog_repositories": [{"scope_id": scope.id, "repository": "example/repo", "state": "read",
                                  "missing": None, "observed_at": at, "stale": False}]}
