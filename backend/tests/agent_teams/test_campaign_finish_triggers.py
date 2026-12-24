"""#1500: Mail and the four ways to publish a confirmed campaign snapshot."""
import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app import main
from app.models.database import AgentTeamPreset, MailAgentSession, MailMessage, OperationsFinding
from app.services import campaign_ask_service as asks
from app.services import campaign_finish_service as finish
from app.services import campaign_snapshot_service as snapshots
from app.services import provider_upgrade
from app.services.operations_health_service import CAMPAIGN_FINISH_POLL_FAILED, operations_health_service
from app.models.schemas import MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from tests import auth_clients as callers
from tests.agent_teams.test_campaign_asks import _answer, _ask, _supervisor_reply
from tests.agent_teams.test_campaign_asks import team as team
from tests.agent_teams.test_campaign_finish import path, start
from tests.agent_teams.test_campaign_finish import client as client
from tests.agent_teams.test_campaign_finish import github as github
from tests.agent_teams.test_campaign_record import db as db
from tests.agent_teams.test_campaign_record import isolated_snapshot_state
from tests.agent_teams.test_campaign_record import world as world
from tests.agent_teams.test_campaign_snapshot import OPERATOR, _second_session
from tests.test_test_instance import startup_calls  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def hold_test_wakeups(monkeypatch):
    async def nudge(*args, **kwargs):
        return []

    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", nudge)


@pytest_asyncio.fixture
async def live_member(db, team):
    db.add(MailAgentSession(
        member_id=team.leader.id, team_slot_id=team.leader_slot.id, team_preset_id=team.world.team,
        source="mcp", session_key="live-finish-fixture", mailbox_status="connected",
        capability_token_hash="fixture", last_seen_at=datetime.now(UTC).replace(tzinfo=None),
    ))
    await db.commit()


async def run_for(db, campaign):
    from app.models.database import CampaignFinishRun

    return await db.get(CampaignFinishRun, campaign.id, populate_existing=True)


async def final_for(db, campaign):
    await db.refresh(campaign)
    assert campaign.status == "finished"
    return await snapshots.latest(db, campaign.id)


async def test_leader_finish_request_uses_its_own_records_and_verifier_keeps_its_question(monkeypatch):
    sender = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(asks.agent_mail_service, "send_message", sender)
    version = SimpleNamespace(
        campaign_id=1, id=2, version=1, calculation_version="test",
        payload={"metrics": [{"name": "issues_in_scope", "value": 2, "coverage": "full", "sample_count": 2}]},
    )

    await asks._send_ask(None, 1, version, "leader", "member:10", 10, None, 1, finish=True)
    await asks._send_ask(None, 1, version, "verifier", "member:11", 11, None, 1, finish=True)
    leader, verifier = (call.args[1].body_markdown for call in sender.await_args_list)
    leader_question = leader.partition("**Question**\n")[2].lower()
    verifier_question = verifier.partition("**Question**\n")[2]

    assert "**Key numbers**\n- issues_in_scope: 2" in leader
    assert asks.page_link(version.campaign_id, version.id) in leader
    assert "use your own records" in leader_question and "the snapshot numbers are context" in leader_question
    assert "plan approvals and rejections" in leader_question and "scope amendments" in leader_question
    assert "which plans did you send back, and why" in leader_question
    assert "which items did you reassign or split, and what triggered each change" in leader_question
    assert "where did you wait on the director or supervisor" in leader_question
    assert "what decision would have removed the wait" in leader_question
    assert "what one change to the charter or team setup" in leader_question
    assert "give the item numbers as evidence" in leader_question
    assert "cite an item number or pr number for every claim" in leader_question
    assert '"not recorded"' in leader_question
    assert verifier_question == asks.ROLE_QUESTIONS["verifier"]
    assert verifier_question.lower() != leader_question


@pytest.mark.invariant
async def test_finish_asks_each_role_once_and_all_valid_replies_freeze(db, team, client, github, live_member, page):
    campaign = team.campaign
    actor_token = "fixture-finish-supervisor-token"
    team.actor.token_hash = sha256(actor_token.encode()).hexdigest()
    await db.commit()
    actor_headers = {"Authorization": f"Bearer {actor_token}"}
    inbox_path = "/api/v1/external/agent-mail/supervisor-inbox"
    prior = await _ask(db, team, client=github)
    response = await start(client, campaign)
    assert response.status_code == 200 and response.json()["status"] == "finishing"
    run = await run_for(db, campaign)
    stage_id = response.json()["staged_snapshot_id"]
    roots = [await db.get(MailMessage, root_id) for root_id in run.request_ids]
    keys = {root.payload["agent_key"]: root.id for root in roots}
    assert {root.payload["agent_key"]: root.payload["role"] for root in roots} == {
        f"member:{team.leader.id}": "leader", f"member:{team.v1.id}": "verifier",
        f"member:{team.v2.id}": "verifier", f"supervisor:{team.actor.id}": "supervisor",
    }
    assert len(roots) == 4 and all(root.payload["snapshot_version_id"] == stage_id for root in roots)
    supervisor_id = keys[f"supervisor:{team.actor.id}"]
    inbox = await client.get(inbox_path, headers=actor_headers)
    assert inbox.status_code == 200, inbox.text
    request, = inbox.json()
    assert (request["id"], request["kind"], request["request_status"]) == (supervisor_id, "context_request", "pending")
    request_path = f"/api/v1/external/agent-mail/requests/{supervisor_id}"
    receipt = await client.post(f"{request_path}/actor-ack", headers=actor_headers)
    assert receipt.status_code == 200, receipt.text
    assert (receipt.json()["request_status"], receipt.json()["answered"]) == ("pending", False)
    status = await client.get(f"{request_path}/status", headers=actor_headers)
    assert status.status_code == 200, status.text
    assert (status.json()["request_status"], status.json()["answered"]) == ("pending", False)
    views = (await page(campaign))["finishing"]["views"]
    assert next(view["status"] for view in views if view["role"] == "supervisor") == "pending"
    with pytest.raises(PermissionError, match="thread_not_authorized"):
        await agent_mail_service.require_member_thread(db, supervisor_id, team.leader.id)
    assert (await db.get(MailMessage, prior.id, populate_existing=True)).request_status == "superseded"
    assert (await start(client, campaign)).json() == response.json()
    assert list((await db.scalars(select(MailMessage.id).where(
        MailMessage.payload["snapshot_version_id"].as_integer() == stage_id))).all()) == run.request_ids
    for member in (team.leader, team.v1):
        await _answer(db, keys[f"member:{member.id}"], member)
    reply_path = f"/api/v1/external/agent-mail/threads/{supervisor_id}/replies"
    reply = await client.post(reply_path, headers=actor_headers, json={"body_markdown": "Process view."})
    assert reply.status_code == 200, reply.text
    receipt = await client.post(f"{request_path}/actor-ack", headers=actor_headers)
    assert receipt.status_code == 200, receipt.text
    assert (receipt.json()["request_status"], receipt.json()["answered"]) == ("answered", True)
    inbox = await client.get(inbox_path, headers=actor_headers)
    assert inbox.status_code == 200 and inbox.json()[0]["request_status"] == "answered"
    views = (await page(campaign))["finishing"]["views"]
    assert next(view["status"] for view in views if view["role"] == "supervisor") == "answered"
    assert await finish.advance(db, campaign.id) is None
    await _answer(db, keys[f"member:{team.v2.id}"], team.v2)
    assert await finish.advance(db, campaign.id) is not None
    final = await final_for(db, campaign)
    assert final.version == 1
    assert all((await run_for(db, campaign)).reply_ids)
    assert await finish.advance(db, campaign.id) is None
    assert (await final_for(db, campaign)).id == final.id


@pytest.mark.invariant
async def test_frozen_lessons_keep_changes_recorded_suggestions_and_the_sealed_finish_views(
        db, team, client, github, live_member, monkeypatch):
    campaign = team.campaign
    prior = await _ask(db, team, client=github)
    await _answer(db, prior.id, team.leader, "A view from an earlier ask.")
    await asks.record_lesson(db, campaign, prior.id, text="Consider splitting the queue.", actor=OPERATOR, client=github)
    marker = snapshots.ChangeMarker(
        at=campaign.started_at + timedelta(hours=1), source="agent_team_service.update_work_settings",
        fields=["max_item_effort_minutes"], before=snapshots.MarkerSide(items=3, median_seconds=120, small_sample=True),
        after=snapshots.MarkerSide(items=0, median_seconds=None, small_sample=False), straddling=1, unknown=1,
    )
    flow = snapshots.FlowSection(merges=5, unknown_merges=0, weeks=[], markers=[marker], marker_coverage="partial",
                                 coverage="partial", unknown_reasons=["dispatch_not_recorded"])
    monkeypatch.setattr(snapshots, "_flow", AsyncMock(return_value=flow))
    assert (await start(client, campaign)).json()["status"] == "finishing"
    run = await run_for(db, campaign)
    roots = [await db.get(MailMessage, request_id) for request_id in run.request_ids]
    leader = next(root for root in roots if root.recipient_member_id == team.leader.id)
    await _answer(db, leader.id, team.leader, "A view captured at the finish.")
    lesson_payload = {
        "kind": "campaign_ask_lesson", "campaign_id": campaign.id, "request_id": leader.id,
        "snapshot_version_id": leader.payload["snapshot_version_id"],
    }
    db.add_all([
        MailMessage(kind="message", sender_type="member", sender_member_id=team.builder.id, thread_root_id=leader.id,
                    delivery_key=f"{asks.LESSON_KEY_PREFIX}{leader.id}", payload=lesson_payload,
                    body_markdown="A member message labelled as a lesson."),
        MailMessage(kind="message", sender_type="system", thread_root_id=leader.id,
                    delivery_key=f"another-action:{leader.id}", payload=lesson_payload,
                    body_markdown="A system message from another action."),
    ])
    await db.commit()
    frozen = await client.post(path(campaign) + "/freeze-now")
    assert frozen.status_code == 200

    snapshot_url = f"/api/v1/factory/campaigns/{campaign.id}/snapshot"
    lessons = (await client.get(snapshot_url)).json()["snapshot"]["lessons"]
    assert lessons["changes"] == [marker.model_dump(mode="json")]
    assert lessons["change_coverage"] == "partial" and lessons["timing_coverage"] == "partial"
    assert lessons["timing_unknown_reasons"] == ["dispatch_not_recorded"]
    assert [row["text"] for row in lessons["unacted_suggestions"]] == ["Consider splitting the queue."]
    assert {view["agent_label"]: (view["status"], view["body"]) for view in lessons["views"]} == {
        team.leader.display_name: ("received", "A view captured at the finish."),
        team.v1.display_name: ("not_received", None),
        team.v2.display_name: ("not_received", None),
        team.actor.display_name: ("not_received", None),
    }
    final = await final_for(db, campaign)
    assert final.payload["lessons"] == lessons
    visible = await asks.list_asks(db, campaign, github)
    leader_view = next(view for view in visible if view.id == leader.id)
    assert leader_view.current_version_id == final.id and leader_view.version_changed is True
    assert leader_view.metrics_unchanged is True

    later = await _ask(db, team, client=github)
    await _answer(db, later.id, team.leader, "A view from after the freeze.")
    await asks.record_lesson(db, campaign, later.id, text="A later note.", actor=OPERATOR, client=github)
    recalculated = await snapshots.recompute(db, campaign, github, actor=OPERATOR)
    assert recalculated.lessons.model_dump(mode="json") == lessons
    assert (await client.get(snapshot_url)).json()["snapshot"]["lessons"] == lessons


@pytest.mark.invariant
async def test_frozen_lessons_leave_unrecorded_changes_unknown(db, team, client, monkeypatch):
    monkeypatch.setattr(snapshots, "_flow", AsyncMock(return_value=None))
    assert (await start(client, team.campaign)).json()["status"] == "finished"
    lessons = (await final_for(db, team.campaign)).payload["lessons"]
    assert lessons["changes"] is None
    assert (lessons["change_coverage"], lessons["timing_coverage"]) == ("unavailable", "unavailable")
    assert lessons["timing_unknown_reasons"] == ["change_comparison_not_recorded"]


@pytest.mark.parametrize("duration", [None, 60])
@pytest.mark.invariant
async def test_deadline_freezes_at_default_or_director_duration(db, team, client, live_member, duration):
    campaign = team.campaign
    response = await start(client, campaign)
    assert response.status_code == 200
    staged = await finish.staged_snapshot(db, campaign.id)
    if duration is not None:
        changed = await client.patch(path(campaign) + "/time-limit", json={"duration_seconds": duration})
        assert changed.status_code == 200, changed.text
    deadline = staged.created_at + timedelta(seconds=duration or 7200)
    assert (await run_for(db, campaign)).deadline_at == deadline
    assert await finish.advance(db, campaign.id, now=deadline - timedelta(microseconds=1)) is None
    assert await finish.advance(db, campaign.id, now=deadline) is not None
    assert (await final_for(db, campaign)).version == 1
    assert (await run_for(db, campaign)).reply_ids == [None] * 4


@pytest.mark.invariant
async def test_known_absence_of_live_sessions_freezes_during_confirmation(db, team, client):
    response = await start(client, team.campaign)
    assert response.status_code == 200 and response.json()["status"] == "finished"
    assert len((await run_for(db, team.campaign)).request_ids) == 4
    assert (await final_for(db, team.campaign)).version == 1


@pytest.mark.parametrize("read_error", [None, TimeoutError, OSError])
@pytest.mark.invariant
async def test_unproven_native_liveness_does_not_freeze(db, team, client, monkeypatch, read_error):
    async def unknown(*args, **kwargs):
        if read_error is not None:
            raise read_error
        return SimpleNamespace(slots=[SimpleNamespace(state="unknown", reason="binding_changed")])

    monkeypatch.setattr(finish, "observe_team", unknown, raising=False)
    campaign_id = team.campaign.id
    response = await start(client, team.campaign)
    assert response.status_code == 200 and response.json()["status"] == "finishing"
    assert await finish.advance(db, campaign_id) is None
    assert await snapshots.latest(db, campaign_id) is None


@pytest.mark.invariant
async def test_director_only_controls_and_repeat_freeze(db, team, client, live_member):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200
    async with callers.agent(main.app, db, slot_id=team.leader_slot.id) as agent:
        agent_token = {"X-Synth-City-Session-Token": agent.headers["X-Synth-City-Session-Token"]}
        for method, suffix, body in (("PATCH", "/time-limit", {"duration_seconds": 60}),
                                    ("POST", "/freeze-now", {})):
            assert (await client.request(method, path(campaign) + suffix, json=body,
                                         headers={"X-Synth-City-Operator-Token": ""})).status_code == 401
            refused = await client.request(method, path(campaign) + suffix, json=body, headers=agent_token)
            assert refused.status_code == 403 and "director_action_not_via_mail" in refused.text
    assert await snapshots.latest(db, campaign.id) is None
    first = await client.post(path(campaign) + "/freeze-now")
    assert first.status_code == 200, first.text
    assert (await client.post(path(campaign) + "/freeze-now")).json() == first.json()
    assert (await final_for(db, campaign)).version == 1


@pytest.mark.invariant
async def test_extension_fences_a_previously_due_timeout(db, team, client, live_member, monkeypatch):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200
    deadline = (await run_for(db, campaign)).deadline_at
    publish = finish._publish

    async def extend_before_publication(*args, **kwargs):
        assert (await client.patch(path(campaign) + "/time-limit", json={"duration_seconds": 14400})).status_code == 200
        return await publish(*args, **kwargs)

    monkeypatch.setattr(finish, "_publish", extend_before_publication)
    assert await finish.advance(db, campaign.id, now=deadline) is None
    assert await snapshots.latest(db, campaign.id) is None


@pytest.mark.invariant
async def test_the_poller_enrolls_a_pre_upgrade_finish_once(db, team, client, live_member, tmp_path):
    campaign = team.campaign
    assert (await start(client, campaign)).json()["status"] == "finishing"
    run = await run_for(db, campaign)
    for root_id in run.request_ids:
        await db.delete(await db.get(MailMessage, root_id))
    await db.delete(run)
    await db.commit()  # State left by #1261, with its staged version and no finish run.
    engine, sessions = await _second_session(tmp_path)
    try:
        await finish.poll_once(sessions)
        recovered = (await run_for(db, campaign)).request_ids
        assert len(recovered) == 4
        await finish.poll_once(sessions)
        assert (await run_for(db, campaign)).request_ids == recovered
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("db")
async def test_finish_poller_reports_unexpected_error_and_recovers(monkeypatch, caplog, tmp_path):
    engine, sessions = await _second_session(tmp_path)
    next_tick = asyncio.Event()
    allow_success = asyncio.Event()
    recovered = asyncio.Event()
    calls = 0

    async def poll():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("private database contents")
        if calls == 2:
            next_tick.set()
            await allow_success.wait()
            return 0
        recovered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(operations_health_service, "_session", sessions)
    monkeypatch.setattr(finish, "poll_once", poll)
    monkeypatch.setattr(finish, "POLL_INTERVAL_SECONDS", 0)
    try:
        async with finish.poller():
            await asyncio.wait_for(next_tick.wait(), timeout=2)
            assert CAMPAIGN_FINISH_POLL_FAILED in (await operations_health_service.health())["reasons"]
            async with sessions() as db:
                finding = (await db.scalars(select(OperationsFinding))).one()
                assert finding.status == "open"
                assert finding.detail == "Campaign finish poll unavailable (RuntimeError)."
            assert "private database contents" not in caplog.text

            allow_success.set()
            await asyncio.wait_for(recovered.wait(), timeout=2)
            assert CAMPAIGN_FINISH_POLL_FAILED not in (await operations_health_service.health())["reasons"]
            async with sessions() as db:
                finding = await db.get(OperationsFinding, finding.id)
                assert finding.status == "resolved"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("test_instance", [False, True])
async def test_running_app_starts_and_cancels_the_finish_poller(monkeypatch, startup_calls, test_instance):
    monkeypatch.setattr(main.settings, "test_instance", test_instance)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def no_upgrade():
        pass

    async def observe_poll():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(provider_upgrade, "upgrade_providers", no_upgrade)
    monkeypatch.setattr(finish, "poll_once", observe_poll)
    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert entered.is_set()
        assert not cancelled.is_set()
    assert cancelled.is_set()


@pytest.mark.invariant
async def test_freeze_seals_missing_asks_and_allows_a_fresh_ask(db, team, client, github):
    campaign = team.campaign
    assert (await start(client, campaign)).json()["status"] == "finished"
    run = await run_for(db, campaign)
    roots = [await db.get(MailMessage, request_id, populate_existing=True) for request_id in run.request_ids]
    leader = next(root for root in roots if root.recipient_member_id == team.leader.id)
    assert leader.request_status == "superseded"
    with pytest.raises(asks.AskError) as refused:
        await asks.record_lesson(db, campaign, leader.id, text="Test lesson", actor=OPERATOR)
    assert refused.value.code == "campaign_ask_not_found"
    new_ask = await _ask(db, team, client=github)
    assert new_ask.id != leader.id
    # #1575: the sealed requests stay in the list, closed, and the fresh ask follows them.
    listed = await asks.list_asks(db, campaign, github)
    assert [view.id for view in listed] == [*run.request_ids, new_ask.id]
    assert [view.status for view in listed] == ["superseded"] * len(run.request_ids) + ["open"]


@pytest.mark.invariant
async def test_every_ask_is_listed_with_its_kind_and_a_late_reply_does_not_reopen_a_closed_request(db, team, client, github):
    campaign = team.campaign
    director = await _ask(db, team, client=github, director_question="How many tests did the campaign add?")
    await _answer(db, director.id, team.leader, "Forty.")
    assert (await start(client, campaign)).json()["status"] == "finished"
    run = await run_for(db, campaign)
    roots = [await db.get(MailMessage, request_id) for request_id in run.request_ids]
    leader_finish = next(root.id for root in roots if root.recipient_member_id == team.leader.id)
    supervisor_finish = next(root.id for root in roots if root.recipient_member_id is None)
    # Member answers to closed requests are refused. The actor reply path keeps the Supervisor's late reply
    # without reopening its superseded request.
    with pytest.raises(ValueError, match="superseded context requests cannot be answered"):
        await _answer(db, leader_finish, team.leader, "A view that came after the freeze.")
    await _supervisor_reply(db, supervisor_finish, team.actor, "A process view that came after the freeze.")
    listed = {view.id: view for view in await asks.list_asks(db, campaign, github)}
    assert set(listed) == {director.id, *run.request_ids}
    assert (listed[director.id].kind, listed[director.id].status) == ("director", "answered")
    assert listed[director.id].director_question == "How many tests did the campaign add?"
    assert {listed[request_id].kind for request_id in run.request_ids} == {"finish"}
    # #1575: every ask shows the standard question that it stored, and only that section of its body.
    assert listed[director.id].role_question == asks.ROLE_QUESTIONS["leader"]
    finish_questions = {**asks.ROLE_QUESTIONS, "leader": asks.LEADER_FINISH_QUESTION}
    assert all(listed[request_id].role_question == finish_questions[listed[request_id].role]
               for request_id in run.request_ids)
    assert all("Key numbers" not in (view.role_question or "") and "**The Director also asks**" not in (view.role_question or "")
               for view in listed.values())
    assert asks._role_question("A body in an older format, without the heading.") is None
    # The reply is kept, but the request stays closed: Record a lesson is not offered for it.
    assert listed[supervisor_finish].reply is not None and listed[supervisor_finish].status == "superseded"
    assert {listed[request_id].status for request_id in run.request_ids if request_id != supervisor_finish} == {"superseded"}
    with pytest.raises(asks.AskError) as refused:
        await asks.record_lesson(db, campaign, supervisor_finish, text="Late lesson", actor=OPERATOR)
    assert refused.value.code == "campaign_ask_not_found"


@pytest.mark.parametrize("sender_type,delivery_prefix", [("member", ""), ("system", "other:")])
@pytest.mark.invariant
async def test_only_owned_campaign_ask_roots_are_listed_or_superseded(db, team, client, github, live_member,
                                                                    sender_type, delivery_prefix):
    campaign = team.campaign
    prior = await _ask(db, team, client=github)
    request = await db.get(MailMessage, prior.id)
    copy = MailMessage(
        kind="context_request", sender_type=sender_type, recipient_member_id=team.leader.id,
        sender_member_id=team.builder.id if sender_type == "member" else None,
        request_status="pending", body_markdown="Unrelated request",
        payload=dict(request.payload), delivery_key=f"{delivery_prefix}{request.delivery_key}10",
    )
    db.add(copy)
    await db.commit()
    assert [view.id for view in await asks.list_asks(db, campaign, github)] == [prior.id]
    assert (await start(client, campaign)).json()["status"] == "finishing"
    await db.refresh(copy)
    assert copy.request_status == "pending"
    assert copy.id not in [view.id for view in await asks.list_asks(db, campaign, github)]


# #1530: the finishing status on the campaign page snapshot, read only. The page reads GitHub through the factory route.
@pytest_asyncio.fixture
async def page(client, github, monkeypatch):
    from app.api.v1 import factory as factory_api

    monkeypatch.setattr(factory_api, "github_client", github)

    async def read(campaign, **params):
        response = await client.get(f"/api/v1/factory/campaigns/{campaign.id}/snapshot", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async with isolated_snapshot_state():
        yield read


@pytest.mark.invariant
@pytest.mark.parametrize("with_supervisor", [True, False])
async def test_finishing_page_shows_one_unanswered_view_and_the_run_deadline(
        db, team, client, page, live_member, with_supervisor):
    campaign = team.campaign
    if not with_supervisor:
        preset = await db.get(AgentTeamPreset, team.world.team)
        preset.supervisor_actor_id = None
        await db.commit()
    assert (await start(client, campaign)).status_code == 200
    run = await run_for(db, campaign)
    roots = {root.payload["agent_key"]: root.id for root in [await db.get(MailMessage, i) for i in run.request_ids]}
    for member in (team.leader, team.v1):
        await _answer(db, roots[f"member:{member.id}"], member)
    if with_supervisor:
        await _supervisor_reply(db, roots[f"supervisor:{team.actor.id}"], team.actor)
    # V1 review 557: an ordinary note in V2's thread, on the pinned version, is not an answer (the freeze ignores it).
    note = await agent_mail_service.send_message(db, MailMessageCreate(
        kind="message", thread_root_id=roots[f"member:{team.v2.id}"], sender_member_id=team.v2.id,
        body_markdown="A note, not my view."))
    assert (await db.get(MailMessage, note.id)).payload["snapshot_version_id"] == (await finish.staged_snapshot(db, campaign.id)).id
    finishing = (await page(campaign))["finishing"]
    staged = await finish.staged_snapshot(db, campaign.id)
    assert finishing["deadline_at"] == run.deadline_at.isoformat()
    assert finishing["snapshot_taken_at"] == staged.created_at.isoformat()
    names = {f"member:{team.leader.id}": "L1", f"member:{team.v1.id}": "V1", f"member:{team.v2.id}": "V2"}
    if with_supervisor:
        names[f"supervisor:{team.actor.id}"] = "Supervisor"
    assert roots.keys() == names.keys()
    roles = {key: (await db.get(MailMessage, request_id)).payload["role"] for key, request_id in roots.items()}
    pending = f"member:{team.v2.id}"
    assert finishing["views"] == [
        {"role": roles[key], "name": names[key], "answered": key != pending,
         "status": "pending" if key == pending else "answered"} for key in roots]
    # V1 review 557: a time limit that the Director changes while finishing reaches the page as the persisted deadline.
    default = run.deadline_at  # run_for refreshes this same object
    changed = await client.patch(path(campaign) + "/time-limit", json={"duration_seconds": 14400})
    assert changed.status_code == 200, changed.text
    extended = (await run_for(db, campaign)).deadline_at
    assert extended != default
    assert (await page(campaign))["finishing"]["deadline_at"] == extended.isoformat()


async def test_finishing_page_status_is_null_after_freeze_now(db, team, client, page, live_member):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200
    assert (await page(campaign))["finishing"] is not None
    assert (await client.post(path(campaign) + "/freeze-now")).status_code == 200
    frozen = await page(campaign)
    assert frozen["campaign"]["status"] == "finished" and frozen["finishing"] is None


async def test_finishing_page_status_is_null_for_active_and_repository_reads(db, team, client, page, live_member):
    campaign = team.campaign
    assert (await page(campaign))["finishing"] is None
    assert (await start(client, campaign)).status_code == 200
    assert (await page(campaign, repository="o/a1"))["finishing"] is None
    assert (await page(campaign))["finishing"] is not None


@pytest.mark.invariant
async def test_finishing_page_read_writes_and_seals_nothing(db, team, client, page, live_member):
    campaign = team.campaign
    assert (await start(client, campaign)).status_code == 200

    async def mail_state():
        rows = (await db.execute(select(MailMessage.id, MailMessage.request_status)
                                 .execution_options(populate_existing=True))).all()
        return sorted(rows)
    before = await mail_state()
    for _ in range(2):
        assert (await page(campaign))["finishing"]["views"]
    assert await mail_state() == before
