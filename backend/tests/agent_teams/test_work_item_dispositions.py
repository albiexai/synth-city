"""Regression coverage for deliberate dispositions and genuine attention."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import null, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.agent_teams import list_github_work_items
from app.models.database import (
    AgentPaneBinding, FactoryAuditEvent, GithubWorkItem, MailAgentSession, MailTeamMember, TeamGithubScope,
)
from app.models.factory_schemas import WorkFilters
from app.models.schemas import SplitWorkItemRequest, WaitWorkItemRequest
from app.services import factory_projection_service as factory
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.factory_audit_service import derive_actor
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.github_coordination_service import CoordinationError
from app.services.github_work_item_disposition_service import (
    clear_disposition, pending_dispatch_allowed, record_disposition,
)
from app.services.github_work_item_projection import _reload_work_item_response
from tests.agent_teams.test_agent_team_summary import InspectionAttention, _summary_database, seed, service
from tests.agent_teams.test_github_coordination import _make_team
from tests.auth_clients import anonymous, director, gated_app

pytestmark = pytest.mark.asyncio


async def mark(db, item, request):
    return await record_disposition(
        db, scope_id=item.scope_id, work_item_id=item.id, request=request,
        actor=derive_actor(actor_kind="operator"),
    )


async def old_mark(db, item, request):
    """A mark of a pending item from before the upgrade. From #3174 a new one is refused."""
    item.attention_disposition = {**request.model_dump(), "audit_event_id": 7}
    await db.commit()


async def attention_work(db, scope):
    return await factory.work_list(db, WorkFilters(scope_id=scope.id, category="attention"), 20, None)


def split(*numbers):
    return SplitWorkItemRequest(kind="split", part_issue_numbers=list(numbers), reason="Smaller issues own the work")


@pytest.mark.invariant
async def test_partial_split_stays_visible_without_counting_as_attention(tmp_path, monkeypatch):
    async with _summary_database(tmp_path) as db:
        team, scope, (parent, first, second, unrelated) = await seed(
            db, ("escalated", "merged", "dispatched", "escalated"))
        parent.escalation_reason = "owner_idle_timeout"
        unrelated.escalation_reason = "abandoned_by_operator"
        await db.commit()
        await mark(db, parent, split(2, 3, 5))
        expected = {"kind": "split", "part_issue_numbers": [2, 3, 5], "merged_count": 1,
                    "total_count": 3, "ready_to_end": False}
        legacy = await _reload_work_item_response(db, parent.id)
        assert legacy.dispatch_status == "escalated"
        assert legacy.display_state.model_dump() == expected
        request = SimpleNamespace(state=SimpleNamespace())
        listing = await list_github_work_items(team.id, request, limit=20, db=db, visibility=("public",))
        assert next(row for row in listing.items if row.id == parent.id).display_state.model_dump() == expected
        assert legacy.retry_block_code == "work_item_split"
        assert not await github_dispatch_service.can_auto_retry_from_issue_update(db, parent)
        await github_dispatch_service.reset_for_retry(db, parent)
        assert parent.dispatch_status == "escalated"

        detail = (await factory.work_detail(db, parent.id)).work_item
        assert detail.category == "split" and detail.waiting is None
        assert detail.display_state.model_dump() == expected
        all_work = await factory.work_list(db, WorkFilters(scope_id=scope.id), 20, None)
        assert all_work.counts.attention == 1 and all_work.counts.split == 1
        attention = await attention_work(db, scope)
        assert attention.total == 1
        assert [row.item.id for row in attention.items] == [unrelated.id]

        monkeypatch.setattr("app.services.github_operator_attention_service.hold_code", lambda: None)
        summary, progress = service(monkeypatch, attention=InspectionAttention())
        view = await summary.summary(db, team.id)
        assert view.campaign.attention_count == 1
        assert view.campaign.dispositions[0].display_state.model_dump() == expected
        assert parent.id not in progress.calls
        assert all(signal.work_item_id != parent.id for signal in view.attention)
        assert any(signal.work_item_id == unrelated.id for signal in view.attention)


@pytest.mark.parametrize("started", [None, datetime(2026, 7, 4)], ids=["unstarted", "started"])
async def test_waiting_work_is_held_until_readmission(db, started):
    team, scope, (pending, dependency, escalated) = await seed(db, ("pending", "pending", "escalated"))
    request = WaitWorkItemRequest(kind="waiting", dependency_issue_number=2, reason="Wait for data migration")
    pending.first_brief_at = started
    await old_mark(db, pending, request)
    await mark(db, escalated, request)
    view = await AgentTeamCampaignService().summary(db, team.id)
    assert view.attention_count == 0
    assert {row.issue_number for row in view.dispositions} == {1, 3}
    assert [row.issue_number for row in view.dispatch_order] == [2]
    assert await factory._owner_queue_positions(db, [pending.owner_slot_id]) == {dependency.id: (scope.id, 1)}
    assert (await factory.work_detail(db, pending.id)).work_item.display_state.dependency_issue_number == 2

    async def allowed():
        await db.commit()
        return pending.id in await db.scalars(select(GithubWorkItem.id).where(pending_dispatch_allowed()))

    assert not await allowed()  # no poll has judged the mark
    assert not await github_dispatch_service.can_auto_retry_from_issue_update(db, escalated)
    await github_dispatch_service.reset_for_retry(db, escalated)
    assert escalated.dispatch_status == "pending" and escalated.attention_disposition is None

    dependency.dispatch_status = "merged"  # that alone frees nothing: the poll decides
    assert not await allowed()
    pending.dependency_checked_at, pending.dependency_hold = datetime.utcnow(), {"mark_event_id": 7}
    assert not await allowed()
    pending.dependency_hold = null()
    assert await allowed() and pending.attention_disposition is not None
    assert [r.issue_number for r in (await AgentTeamCampaignService().summary(db, team.id)).dispatch_order] == [1, 3]
    assert (await factory._owner_queue_positions(db, [pending.owner_slot_id]))[pending.id] == (scope.id, 1)


async def test_unmarked_escalation_and_failed_work_still_need_attention(db, monkeypatch):
    team, scope, (escalated, failed, waiting) = await seed(db, ("escalated", "failed", "escalated"))
    escalated.escalation_reason = "abandoned_by_operator"
    await db.commit()
    await mark(db, waiting, WaitWorkItemRequest(kind="waiting", dependency_issue_number=10, reason="Dependency"))
    failed.attention_disposition = dict(waiting.attention_disposition)
    await db.commit()
    page = await attention_work(db, scope)
    assert page.counts.attention == 2
    assert {row.item.id for row in page.items} == {escalated.id, failed.id}
    monkeypatch.setattr("app.services.github_operator_attention_service.hold_code", lambda: None)
    snapshot = await github_operator_attention_service.dispatch_snapshot(db, [scope])
    assert {action["work_item_id"] for action in snapshot["actions"]} == {escalated.id, failed.id}
    stale = {"scope_id": scope.id, "issue_number": waiting.issue_number, "kind": "inspect_attempt"}
    milestone = {**stale, "kind": "milestone_acceptance"}
    actions = await github_operator_attention_service._without_retired_actions(db, [stale, milestone])
    assert actions == [milestone]
    assert (await AgentTeamCampaignService().summary(db, team.id)).attention_count == 2


async def test_split_is_ready_to_end_only_after_all_current_repo_parts_merge(db):
    team, scope, (parent, first, second) = await seed(db, ("escalated", "merged", "pending"))
    await mark(db, parent, split(2, 3, 4))
    sibling = TeamGithubScope(preset_id=team.id, repo_owner=scope.repo_owner.upper(),
                              repo_name=scope.repo_name.upper(), repo_path="/private/other-team")
    db.add(sibling)
    await db.flush()
    db.add(GithubWorkItem(scope_id=sibling.id, issue_number=4, issue_title="Part", issue_url="u",
                         github_updated_at=datetime.utcnow(), dispatch_status="merged"))
    second.dispatch_status = "merged"
    second.milestone_replaced_at = datetime.utcnow()
    await db.commit()
    part_view = (await _reload_work_item_response(db, parent.id)).display_state
    assert part_view.merged_count == 2 and not part_view.ready_to_end

    db.add(GithubWorkItem(scope_id=scope.id, issue_number=3, issue_title="Current part", issue_url="u",
                         github_updated_at=datetime.utcnow(), dispatch_status="merged"))
    await db.commit()
    detail = (await factory.work_detail(db, parent.id)).work_item
    assert detail.display_state.ready_to_end and detail.display_state.merged_count == 3
    assert detail.waiting.actor == "leader" and detail.waiting.reason_code == "split_ready_to_end"
    assert parent.dispatch_status == "escalated"
    assert not (await attention_work(db, scope)).items


async def test_disposition_endpoint_authenticates_and_audits_without_taking_a_lease(db, monkeypatch):
    team = await _make_team(db, monkeypatch)
    leader_member_id = team.leader.member_id
    owner = await db.scalar(select(MailTeamMember).where(MailTeamMember.team_slot_id == team.item.owner_slot_id))
    db.add(MailAgentSession(
        member_id=owner.id, provider="codex-cli", source="mcp", session_key="test-non-leader",
        team_preset_id=team.preset.id, team_slot_id=team.item.owner_slot_id,
        capability_token_hash=agent_mail_service.hash_capability_token("test-non-leader-token"),
        bound_pane_pid=1235, bound_pane_proc_start="2",
    ))
    for pid, start, slot_id in ((1234, "1", team.leader.team_slot_id), (1235, "2", team.item.owner_slot_id)):
        db.add(AgentPaneBinding(pane_pid=pid, pane_proc_start=start, slot_id=slot_id, preset_id=team.preset.id))
    await db.commit()
    path = f"/api/v1/agent-teams/github-scopes/{team.scope_id}/work-items/{team.item.id}/disposition"
    request = split(8, 9).model_dump()
    leader = {"X-Synth-City-Session-Token": "fixture-session-token"}
    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        # `mail` is nobody until a request carries the Mail token of an agent.
        async with anonymous(app) as mail, director(app, db, team.preset.id) as directs:
            assert (await mail.put(path, json=request)).status_code == 401
            team.item.dispatch_status = "escalated"
            await db.commit()
            refused = await directs.put(path, json=request)
            assert refused.status_code == 409 and refused.json()["detail"] == "disposition_work_item_reserved"
            await db.refresh(team.lease)
            await db.refresh(team.item)
            team.lease.leased_item_id = None
            team.lease.leased_at = None
            team.lease.lease_token = None
            await db.commit()

            forbidden = await mail.put(path, json=request,
                                       headers={"X-Synth-City-Session-Token": "test-non-leader-token"})
            assert forbidden.status_code == 403, forbidden.text
            assert forbidden.json()["detail"] == "current_leader_required"

            first = await mail.put(path, json=request, headers=leader)
            assert first.status_code == 200, first.text
            replay = await directs.put(path, json={**request, "part_issue_numbers": [9, 8]})
            assert replay.status_code == 200 and replay.json() == first.json()
    events = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "work_item_disposition"))).all()
    assert len(events) == 1 and events[0].id == first.json()["audit_event_id"]
    assert events[0].actor_member_id == leader_member_id
    assert events[0].scope_id == team.scope_id and events[0].sanitized_reason == request["reason"]
    await db.refresh(team.lease, attribute_names=["leased_item_id"])
    assert team.lease.leased_item_id is None


WAIT = WaitWorkItemRequest(kind="waiting", dependency_issue_number=2, reason="Wait for data migration")


async def clear(db, item, reason="No longer needed"):
    return await clear_disposition(db, scope_id=item.scope_id, work_item_id=item.id, reason=reason,
                                   actor=derive_actor(actor_kind="operator"))


async def refused(call):
    with pytest.raises(CoordinationError) as error:
        await call
    return error.value.code, error.value.status


async def test_stopped_item_can_still_wait(db):
    """Also when links hold work. An old mark of a pending item can be repeated, but not changed."""
    _team, scope, (stopped, started, old) = await seed(db, ("escalated", "pending", "pending"))
    started.first_brief_at = datetime.utcnow()
    await db.commit()
    waiting = WaitWorkItemRequest(kind="waiting", dependency_issue_number=9, reason="Wait for data migration")
    await old_mark(db, old, waiting)

    assert (await mark(db, stopped, waiting)).display_state.dependency_issue_number == 9
    assert await refused(mark(db, started, waiting)) == ("disposition_invalid_work_item_state", 409)
    assert (await mark(db, old, waiting)).audit_event_id == 7
    assert await refused(mark(db, old, WAIT)) == ("use_blocked_by_link", 409)


@pytest.mark.parametrize("status, request_of", [("pending", WAIT), ("escalated", WAIT), ("escalated", split(2, 4))])
async def test_clear_is_audited(db, status, request_of):
    _team, _scope, (item, _other) = await seed(db, (status, "pending"))
    item.dependency_hold = {"mark_event_id": 7}
    assert (await clear(db, item)).model_dump() == {"cleared": False}
    marked = [] if status == "pending" else [(await mark(db, item, request_of)).audit_event_id]
    if not marked:
        await old_mark(db, item, request_of)

    cleared = await clear(db, item, "  No longer needed ")

    await db.refresh(item)
    assert (item.dispatch_status, item.attention_disposition) == (status, None)
    # The next poll decides again for a pending item. Nobody evaluates a stopped one without a mark.
    assert item.dependency_hold == ({"mark_event_id": 7} if status == "pending" else None)
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "work_item_disposition").order_by(FactoryAuditEvent.id))).all()
    assert [event.id for event in events] == [*marked, cleared.audit_event_id]
    assert (events[-1].before_values["kind"], events[-1].after_values["kind"], events[-1].sanitized_reason) == (
        request_of.kind, None, "No longer needed")
    assert (await clear(db, item)).model_dump() == {"cleared": False}


async def test_clear_refuses_work_under_way_and_an_empty_reason(db):
    """Between the claim and its brief the start still compares the mark."""
    _team, _scope, (item, _other) = await seed(db, ("pending", "pending"))
    await old_mark(db, item, WAIT)
    assert await refused(clear(db, item, "  ")) == ("disposition_reason_required", 422)
    item.dispatch_status = "dispatched"
    await db.commit()
    assert await refused(clear(db, item)) == ("disposition_invalid_work_item_state", 409)
    await db.refresh(item)
    assert item.attention_disposition["kind"] == "waiting"
