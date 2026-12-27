"""DP-C3a: one rule for which departed issues are in a campaign again, and one end date for its deliveries."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.database import GithubRepositoryName, GithubWorkItem, TeamGithubScope
from app.services import campaign_progress_service as progress
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.campaign_membership import membership
from app.services.campaign_partition import partition
from tests.agent_teams.test_campaign_record import (  # noqa: F401  (fixtures)
    FakeGithub,
    _issue,
    _stopped,
    db as db,
    world as world,
)
from tests.agent_teams.test_campaign_snapshot import (  # noqa: F401  (recorders and the cache fixture)
    AS_OF,
    OPERATOR,
    SYSTEM,
    T0,
    _client,
    _close_undelivered,
    _deliver,
    _measures,
    fresh_cache,
)

ISSUE = ("o/a1", 1)
LEFT, AFTER = T0 + timedelta(days=1), T0 + timedelta(days=2)
LATER_ITEM = [(ISSUE, 6, AFTER)]


def _departure(outcome="deferred", at=LEFT, work_item_id=5):
    return campaigns.CampaignDeparture("o/A1", 1, outcome, "v4.5", None, at, work_item_id)


def _membership(admissions=(), *, departures=None, selected=None, observed_at=AFTER, by_milestone=False):
    result = membership(departures or [_departure()], admissions, {"o/a1": {1}} if selected is None else selected,
                        observed_at=observed_at, cutoff=AS_OF, by_milestone=by_milestone)
    return result.returned, result.departed, result.unverified


BACK, OUT, UNVERIFIED = ({ISSUE}, set(), set()), (set(), {ISSUE}, set()), (set(), {ISSUE}, {ISSUE})


def test_issue_is_back_with_a_later_work_item():
    assert _membership(LATER_ITEM) == BACK
    assert _membership([(ISSUE, 5, AFTER)]) == OUT  # the item that left
    assert _membership(LATER_ITEM, selected={"o/a1": set()}) == OUT
    # The snapshot cannot verify these, so it does not count the issue again, in either kind of campaign.
    for unknown in ({"selected": {}}, {"observed_at": AS_OF + timedelta(days=1)},
                    {"departures": [_departure(work_item_id=None)]}):
        assert _membership(LATER_ITEM, by_milestone=True, **unknown) == UNVERIFIED


def test_milestone_issue_is_back_without_one():
    assert _membership(by_milestone=True) == BACK
    assert _membership(by_milestone=True, selected={"o/a1": set()}) == OUT


def test_label_issue_without_one_stays_out():
    assert _membership() == OUT


def test_superseded_issue_stays_out():
    latest_wins = [_departure("superseded", AFTER - timedelta(hours=1)), _departure()]
    for departures in ([_departure("superseded")], latest_wins):
        assert _membership(LATER_ITEM, departures=departures, by_milestone=True) == OUT


@pytest.mark.parametrize("observed_at", [T0, LEFT, AS_OF + timedelta(days=1)])
def test_reading_older_than_the_departure_changes_nothing(observed_at):
    assert _membership(by_milestone=True, observed_at=observed_at) == OUT


@pytest.mark.asyncio
async def test_partition_equals_the_snapshot_for_the_same_facts(db, world):
    """A milestone campaign: a1#1 was deferred and the milestone still selects it, with no later work item."""
    client = FakeGithub(
        milestones={repo: [{"number": 4, "title": "v4.4"}] for repo in ("a1", "a2")},
        milestone_issues={("a1", 4): [_issue("a1", 1), _issue("a1", 2, state="closed")],
                          ("a2", 4): [_issue("a2", 3, state="closed")]})
    await _deliver(db, world.items[("a1", 2)], LEFT)
    await _close_undelivered(db, world.items[("a2", 3)], LEFT)
    campaign = await campaigns.start(db, world.team, "milestone:v4.4", started_at=T0, actor=OPERATOR)
    (await db.get(GithubWorkItem, world.items[("a1", 1)])).dispatch_status = "cancelled"
    await _stopped(db, world.items[("a1", 1)], "deferred", LEFT, target_milestone="v4.5")

    snapshot = _measures(await snapshots.build_snapshot(db, campaign, client, as_of=AS_OF, cached=False))

    read = await campaigns.members(db, campaign, client)
    selected = {row.repo.lower(): {number for repo, number in read.departures_matching_selector
                                   if repo == row.repo.lower()} for row in read.repositories if row.complete}
    back = membership(read.departures, (), selected, observed_at=AS_OF, cutoff=AS_OF, by_milestone=True).returned
    members = [*read.members, *(read.departures_matching_selector[key] for key in back)]
    issues = {(m.repo.lower(), m.issue_number): SimpleNamespace(
        state=m.state, state_reason=read.state_reasons.get((m.repo.lower(), m.issue_number))) for m in members}
    recorded, done_work, unplaced = await progress.delivery_evidence(
        db, campaign.team_context_key, issues, set(selected))
    rows = [((f"{scope.repo_owner}/{scope.repo_name}".lower(), row.issue_number), row) for row, scope in await db.execute(
        select(GithubWorkItem, TeamGithubScope).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id))]
    result = partition(issues, rows, recorded.keys() | done_work.keys(), unplaced_delivery=unplaced)

    done = list(result.groups.values()).count("done")
    assert (result.total, done, len(result.closed_without_delivery)) == (2, 1, 1)
    assert (result.total, done, len(result.closed_without_delivery), 0) == tuple(
        snapshot[name].value for name in ("issues_in_scope", "merged", "closed_without_delivery", "deferred"))


@pytest.mark.asyncio
async def test_delivery_after_the_end_does_not_count(db, world):
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    end = T0 + timedelta(days=3)
    late = end + timedelta(days=1)
    await _deliver(db, world.items[("a1", 2)], LEFT)
    await _deliver(db, world.items[("a2", 3)], late)
    for number, merged_at in ((("a1", 1), LEFT), (("a2", 3), late)):
        (await db.get(GithubWorkItem, world.items[number])).auto_merged_at = merged_at
    await audit.record_event(  # a delivery that names no issue
        db, event_kind="delivery_evidence", source="test", occurred_at=late, actor=SYSTEM, team_preset_id=world.team,
        delivery_outcome="delivered", action_outcome="applied")
    await db.commit()
    issues = {("o/a1", 1), ("o/a1", 2), ("o/a2", 3)}

    async def evidence(**until):
        recorded, done_work, unplaced = await progress.delivery_evidence(
            db, campaign.team_context_key, issues, {"o/a1", "o/a2"}, **until)
        return set(recorded), set(done_work), unplaced

    assert await evidence() == ({("o/a1", 2), ("o/a2", 3)}, issues, True)
    # a1#2's work row is dated by its last update, which is after the end; its recorded delivery still counts it.
    assert await evidence(until=end.replace(tzinfo=UTC)) == ({("o/a1", 2)}, {("o/a1", 1)}, False)


# #3285: o/a2 was o/old when its closed issue 3 was delivered, and no work row is left.
RENAMED = ("o/a2", 3)
SAME = {"o/old": (2, False), "o/a2": (2, False)}


async def _know(db, names):
    for name, (number, conflict) in names.items():
        await db.merge(GithubRepositoryName(
            name=name, repository_id=number, conflict=conflict, checked_at=datetime.utcnow()))
    await db.commit()


async def _delivered_as_old(db, world, *, at=LEFT, issue=True):
    scope, item = await db.get(TeamGithubScope, world.scopes["a2"]), await db.get(GithubWorkItem, world.items[("a2", 3)])
    scope.repo_name = "old"
    await db.commit()
    if issue:
        await _deliver(db, item.id, at)
    else:
        await audit.record_event(
            db, event_kind="delivery_evidence", source="test", occurred_at=at, actor=SYSTEM, scope_id=scope.id,
            delivery_outcome="delivered", action_outcome="applied")
    scope.repo_name = "a2"
    await db.delete(item)
    await db.commit()
    return await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)


async def _snapshot_counts(db, campaign, **options):
    """The issues with and without a delivery: of the whole campaign and of the renamed repository."""
    found = []
    for repository in (None, "o/a2"):
        measures = _measures(await snapshots.build_snapshot(
            db, campaign, _client(), as_of=AS_OF, repository=repository, **options))
        found.append((measures["merged"].value, measures["closed_without_delivery"].value))
    return found


@pytest.mark.asyncio
@pytest.mark.parametrize("names, watched, counts", [
    (SAME, "a2", True),
    ({}, "a2", False),
    ({**SAME, "o/old": (1, False)}, "a2", False),
    ({**SAME, "o/old": (None, False), "o/a2": (None, False)}, "a2", False),
    ({**SAME, "o/old": (2, True)}, "a2", False),
    ({**SAME, "o/a2": (2, True)}, "a2", False),
    ({**SAME, "o/a3": (2, False)}, "a3", False),  # two watched names: nobody can say whose delivery it is
    ({**SAME, "o/a3": (3, False)}, "a3", True),
], ids=["same", "unknown", "other", "unread", "old_conflict", "new_conflict", "two_watched", "other_watched"])
async def test_a_delivery_under_an_earlier_name_counts_in_every_view(db, world, names, watched, counts):
    if watched not in world.scopes:
        db.add(TeamGithubScope(preset_id=world.team, repo_owner="o", repo_name=watched, repo_path="/private/x", enabled=True))
    await _know(db, names)
    campaign = await _delivered_as_old(db, world)
    assert await progress.earlier_names(db, campaign.team_context_key) == ({"o/old": "o/a2"} if counts else {})
    for repositories in ({"o/a1", "o/a2", "o/a3"}, {"o/a2"}):  # the team, and one repository of it
        recorded, done_work, unplaced = await progress.delivery_evidence(
            db, campaign.team_context_key, {RENAMED}, repositories)
        assert (recorded, done_work, unplaced) == ({RENAMED: LEFT} if counts else {}, {}, False)
    assert await _snapshot_counts(db, campaign, cached=False) == ([(1, 1), (1, 0)] if counts else [(0, 2), (0, 1)])


@pytest.mark.asyncio
async def test_deliveries_under_both_names_are_one_issue(db, world):
    await _know(db, SAME)
    campaign = await _delivered_as_old(db, world)

    async def item_time():
        return (await snapshots.build_snapshot(
            db, campaign, _client(), as_of=AS_OF, cached=False, repository="o/a2")).item_time

    # The pull request statistics do not have the merge under the earlier name, and say so.
    assert "delivery_history_missing" in (await item_time()).unknown_reasons
    again = GithubWorkItem(scope_id=world.scopes["a2"], issue_number=3, issue_title="Again", issue_url="https://x/a2/3",
                           github_updated_at=T0, dispatch_status="pending")
    db.add(again)
    await db.commit()
    await _deliver(db, again.id, AFTER)
    recorded, _, _ = await progress.delivery_evidence(db, campaign.team_context_key, {RENAMED}, {"o/a2"})
    assert recorded == {RENAMED: AFTER}
    assert "delivery_history_missing" not in (await item_time()).unknown_reasons
    assert await _snapshot_counts(db, campaign, cached=False) == [(1, 1), (1, 0)]


@pytest.mark.asyncio
async def test_the_end_of_a_campaign_holds_for_an_earlier_name(db, world):
    await _know(db, SAME)
    campaign = await _delivered_as_old(db, world, at=AFTER)

    async def evidence(**until):
        return (await progress.delivery_evidence(db, campaign.team_context_key, {RENAMED}, {"o/a2"}, **until))[0]

    assert await evidence(until=AFTER) == {RENAMED: AFTER}
    assert await evidence(until=AFTER - timedelta(seconds=1)) == {}


@pytest.mark.asyncio
async def test_a_delivery_under_an_earlier_name_without_an_issue_is_unplaced(db, world):
    campaign = await _delivered_as_old(db, world, issue=False)

    async def unplaced():
        view = _measures(await snapshots.build_snapshot(
            db, campaign, _client(), as_of=AS_OF, cached=False, repository="o/a2"))["closed_without_delivery"]
        return ((await progress.delivery_evidence(db, campaign.team_context_key, {RENAMED}, {"o/a2"}))[2],
                view.unknown_count == 1)

    assert await unplaced() == (False, False)
    await _know(db, SAME)
    assert await unplaced() == (True, True)


@pytest.mark.asyncio
async def test_a_cached_snapshot_is_built_again_when_a_name_is_learned(db, world):
    """GitHub's number of a name comes without an audit event."""
    campaign = await _delivered_as_old(db, world)
    assert await _snapshot_counts(db, campaign) == [(0, 2), (0, 1)]
    await _know(db, SAME)
    assert await _snapshot_counts(db, campaign) == [(1, 1), (1, 0)]
    await _know(db, {"o/old": (2, True)})
    assert await _snapshot_counts(db, campaign) == [(0, 2), (0, 1)]
