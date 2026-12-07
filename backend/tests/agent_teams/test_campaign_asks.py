"""#1260: asking the Leader, the Supervisor or a verifier about a campaign, by Mail (design §6).

An ask references an immutable snapshot version (a row of ``campaign_snapshots``). The request and its reply identify
the same version. State lives in Mail: no ask table. The ask is stale when the current version id differs.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    CampaignSnapshot,
    FactoryAuditEvent,
    GithubCheckRunHistory,
    GithubCheckRunHistoryCoverage,
    GithubRateLimitHistoryCoverage,
    GithubRateLimitWindow,
    GithubWorkItem,
    MailExternalActor,
    MailMessage,
    MailReceipt,
    MailTeamMember,
)
from app.models.schemas import ExternalAgentMailMessageRequest, MailMessageCreate
from app.services import campaign_ask_service as asks
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import AgentMailService
from app.services.github_client import GithubClientResponseError
from app.services.external_agent_mail_service import external_agent_mail_service
from tests.agent_teams.test_campaign_record import (  # noqa: F401  (fixtures)
    FakeGithub,
    _issue,
    db,
    world,
)
from tests.agent_teams.test_campaign_snapshot import _client, fresh_cache  # noqa: F401
from tests.agent_teams.test_campaign_time_went import _checked_items

pytestmark = pytest.mark.asyncio
T0 = datetime(2026, 11, 20, 9, 0, 0)
CUTOFF = T0 + timedelta(days=10)  # fixed: a test never reads the wall clock for a cutoff
OPERATOR = audit.derive_actor(actor_kind="operator")
SYSTEM = audit.derive_actor(actor_kind="system")
mail = AgentMailService()


class Team:
    pass


async def _member(db, preset_id, name, role, position):
    slot = AgentTeamSlot(preset_id=preset_id, position=position, display_name=name, provider="claude",
                         repo_id=name, repo_path=f"/x/{name}", repo_name=name, role=role)
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key=f"team:{preset_id}:{name}", repo_id=name, repo_path=f"/x/{name}",
                            repo_name=name, display_name=name, team_preset_id=preset_id, team_slot_id=slot.id)
    db.add(member)
    await db.flush()
    return slot, member


@pytest_asyncio.fixture
async def team(db, world):  # noqa: F811
    """Team A with a Leader, verifiers V1 and V2, a builder and a bound Supervisor; a live campaign."""
    t = Team()
    preset = await db.get(AgentTeamPreset, world.team)
    t.leader_slot, t.leader = await _member(db, preset.id, "L1", "leader", 0)
    _, t.v1 = await _member(db, preset.id, "V1", " Verifier ", 1)
    _, t.v2 = await _member(db, preset.id, "V2", "verifier", 2)
    _, t.builder = await _member(db, preset.id, "B1", "builder", 3)
    preset.leader_slot_id = t.leader_slot.id
    actor = MailExternalActor(actor_key="sup", display_name="Supervisor", kind="supervisor", token_hash="x")
    db.add(actor)
    await db.flush()
    preset.supervisor_actor_id = actor.id
    t.actor = actor
    await db.commit()
    t.world = world
    t.campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    return t


async def _ask(db, team, role="leader", member=None, client=None, **kwargs):
    kwargs.setdefault("actor", OPERATOR)
    return await asks.create_ask(db, team.campaign, role=role, member_id=member.id if member else None,
                                 client=client or _client(), **kwargs)


async def _list(db, team, client=None):
    """The campaign's asks as the page reads them: the live membership comes from GitHub."""
    return await asks.list_asks(db, team.campaign, client or _client())


async def _answer(db, request_id, member, body="My view."):
    return await mail.send_message(db, MailMessageCreate(kind="answer", thread_root_id=request_id,
                                                         sender_member_id=member.id, body_markdown=body))


async def _supervisor_reply(db, request_id, actor, body="Process view."):
    return await external_agent_mail_service.reply_in_thread(
        db, actor, request_id, ExternalAgentMailMessageRequest(body_markdown=body))


async def _record_changes(db, world):
    """A new record the snapshot reads: an item reaches a new status."""
    item = await db.get(GithubWorkItem, world.items[("a1", 1)])
    item.dispatch_status = "merged"
    await db.commit()


# Each role gets its own question
@pytest.mark.invariant
async def test_the_leader_ask_is_a_context_request_with_its_question_and_the_pinned_version(db, team):
    view = await _ask(db, team, director_question="Why did #1 wait?")
    request = await db.get(MailMessage, view.id)
    assert (request.kind, request.recipient_member_id, request.request_status) == ("context_request", team.leader.id,
                                                                                    "pending")
    assert "coordination and flow" in request.body_markdown.lower() and "Why did #1 wait?" in request.body_markdown
    row = await db.get(CampaignSnapshot, view.referenced_version_id)
    payload = request.payload
    assert (payload["kind"], payload["campaign_id"], payload["snapshot_version_id"], payload["role"]) == (
        "campaign_ask", team.campaign.id, row.id, "leader")
    assert (row.purpose, row.version < 0, row.fingerprint is not None) == ("ask", True, True)


async def test_each_role_has_its_own_question(db, team):
    verifier = await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)
    supervisor = await _ask(db, team, "supervisor")
    assert "quality and rework" in (await db.get(MailMessage, verifier.id)).body_markdown.lower()
    assert "factory and the process" in (await db.get(MailMessage, supervisor.id)).body_markdown.lower()


@pytest.mark.invariant
async def test_a_supervisor_ask_is_a_notice_the_supervisor_can_read(db, team):
    from app.services.agent_team_supervisor_service import is_supervisor_message, supervisor_inbox
    view = await _ask(db, team, "supervisor")
    request = await db.get(MailMessage, view.id)
    assert is_supervisor_message(request) and request.payload["supervisor_actor_id"] == team.actor.id
    assert view.id in [message.id for message in await supervisor_inbox(db, team.actor)]


@pytest.mark.invariant
async def test_a_role_the_team_lacks_is_refused(db, team):
    preset = await db.get(AgentTeamPreset, team.world.team)
    preset.supervisor_actor_id = None
    await db.commit()
    with pytest.raises(asks.AskError) as error:
        await _ask(db, team, "supervisor")
    assert error.value.code == "campaign_ask_role_unavailable"
    with pytest.raises(asks.AskError) as error:  # a builder is not a verifier
        await _ask(db, team, "verifier", team.builder, acknowledge_verifier_warning=True)
    assert error.value.code == "campaign_ask_role_unavailable"


# The verifier warning
@pytest.mark.invariant
async def test_a_live_verifier_ask_needs_the_warning_acknowledged(db, team):
    with pytest.raises(asks.AskError) as error:
        await _ask(db, team, "verifier", team.v1)
    assert error.value.code == "campaign_ask_verifier_warning" and "takes the verifier from review" in error.value.detail
    assert (await db.scalar(select(func.count()).select_from(MailMessage).where(
        MailMessage.kind == "context_request"))) == 0
    assert (await db.scalar(select(func.count()).select_from(CampaignSnapshot))) == 0  # nothing was pinned
    assert (await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)).role == "verifier"


@pytest.mark.invariant
async def test_a_frozen_campaign_needs_no_verifier_warning_and_pins_its_final_version(db, team):
    frozen = await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=T0 + timedelta(days=10))
    assert frozen is not None
    view = await _ask(db, team, "verifier", team.v1)
    final = await snapshots.latest(db, team.campaign.id)
    assert view.referenced_version_id == final.id and final.purpose == "final"
    assert (await db.scalar(select(func.count()).select_from(CampaignSnapshot))) == 1  # nothing was written


# The reply is attached to the right request and version
@pytest.mark.invariant
async def test_a_reply_is_attached_to_its_request_with_the_same_version(db, team):
    first, second = await _ask(db, team), await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)
    await _answer(db, first.id, team.leader, "Queue was the cause.")
    views = {view.id: view for view in await _list(db, team)}
    assert views[first.id].status == "answered" and views[first.id].reply.body == "Queue was the cause."
    assert views[first.id].reply.snapshot_version_id == views[first.id].referenced_version_id
    stored = await db.get(MailMessage, views[first.id].reply.id)  # Mail saved the version on the reply itself
    assert stored.payload["snapshot_version_id"] == views[first.id].referenced_version_id
    assert views[second.id].status == "open" and views[second.id].reply is None


@pytest.mark.invariant
async def test_a_reply_from_another_sender_or_thread_does_not_attach(db, team):
    view = await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)
    with pytest.raises(Exception):  # the Mail service refuses an answer from a member who was not asked
        await _answer(db, view.id, team.v2)
    await mail.send_message(db, MailMessageCreate(kind="message", recipient_member_id=team.v1.id,
                                                  sender_member_id=team.leader.id, body_markdown="Side note."))
    assert (await _list(db, team))[0].status == "open"


@pytest.mark.invariant
async def test_a_note_in_the_thread_is_not_an_answer(db, team):
    view = await _ask(db, team)
    await mail.send_message(db, MailMessageCreate(kind="message", thread_root_id=view.id,
                                                  sender_member_id=team.leader.id, body_markdown="Looking at it."))
    assert (await _list(db, team))[0].status == "open"
    with pytest.raises(asks.AskError) as error:
        await _ask(db, team)
    assert error.value.code == "campaign_ask_open"


@pytest.mark.invariant
async def test_a_supervisor_reply_attaches_and_closes_the_ask(db, team):
    view = await _ask(db, team, "supervisor")
    await _supervisor_reply(db, view.id, team.actor)
    listed = (await _list(db, team))[0]
    assert (listed.status, listed.reply.body) == ("answered", "Process view.")
    stored = await db.get(MailMessage, listed.reply.id)
    assert stored.payload["snapshot_version_id"] == listed.referenced_version_id == listed.reply.snapshot_version_id
    assert (await _ask(db, team, "supervisor")).id != view.id  # the next ask is allowed


@pytest.mark.invariant
async def test_another_actors_reply_in_the_supervisor_thread_does_not_attach(db, team):
    view = await _ask(db, team, "supervisor")
    other = MailExternalActor(actor_key="other", display_name="Other", kind="external_tool", token_hash="y")
    db.add(other)
    await db.commit()
    try:
        await _supervisor_reply(db, view.id, other)
    except Exception:  # refusing it is as good: it never attaches
        await db.rollback()
        await db.refresh(team.campaign)  # a rollback expires what the session loaded
    assert (await _list(db, team))[0].status == "open"


# One open request per agent per campaign
@pytest.mark.invariant
async def test_one_open_request_per_agent_and_campaign(db, team):
    view = await _ask(db, team)
    with pytest.raises(asks.AskError) as error:
        await _ask(db, team)
    assert error.value.code == "campaign_ask_open"
    assert (await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)).role == "verifier"
    await _answer(db, view.id, team.leader)
    again = await _ask(db, team)
    assert again.id != view.id
    assert (await db.get(MailMessage, again.id)).delivery_key.endswith(":2")


@pytest.mark.invariant
async def test_two_concurrent_callers_for_one_agent_get_one_request_and_one_conflict(db, team):
    maker = async_sessionmaker(db.bind, expire_on_commit=False)

    async def call():
        async with maker() as session:
            campaign = await campaigns.current(session, team.world.team)
            try:
                return await asks.create_ask(session, campaign, role="leader", member_id=None, client=_client(),
                                             actor=OPERATOR)
            except asks.AskError as error:
                return error

    results = await asyncio.gather(call(), call())
    errors = [r for r in results if isinstance(r, asks.AskError)]
    assert len(errors) == 1 and errors[0].code == "campaign_ask_open"
    assert (await db.scalar(select(func.count()).select_from(MailMessage).where(
        MailMessage.kind == "context_request"))) == 1


@pytest.mark.invariant
async def test_a_reply_racing_a_second_ask_cannot_open_two(db, team):
    view = await _ask(db, team)
    await _answer(db, view.id, team.leader)
    maker = async_sessionmaker(db.bind, expire_on_commit=False)

    async def call():
        async with maker() as session:
            campaign = await campaigns.current(session, team.world.team)
            try:
                return await asks.create_ask(session, campaign, role="leader", member_id=None, client=_client(),
                                             actor=OPERATOR)
            except asks.AskError as error:
                return error

    results = await asyncio.gather(call(), call(), call())
    assert sum(1 for r in results if not isinstance(r, asks.AskError)) == 1
    open_now = [v for v in await _list(db, team) if v.status == "open"]
    assert len(open_now) == 1


@pytest.mark.invariant
async def test_a_failed_send_leaves_no_snapshot_row(db, team, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("mail down")

    monkeypatch.setattr(asks.agent_mail_service, "send_message", broken)
    with pytest.raises(RuntimeError):
        await _ask(db, team)
    await db.rollback()
    assert (await db.scalar(select(func.count()).select_from(CampaignSnapshot))) == 0


# The version: reuse, final-only reads, freeze and recompute unchanged
@pytest.mark.invariant
async def test_two_asks_at_unchanged_records_share_one_version_and_a_change_makes_a_new_one(db, team):
    one = await _ask(db, team)
    two = await _ask(db, team, "supervisor")
    assert one.referenced_version_id == two.referenced_version_id
    assert (await db.scalar(select(func.count()).select_from(CampaignSnapshot))) == 1
    await _record_changes(db, team.world)
    three = await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)
    assert three.referenced_version_id != one.referenced_version_id
    rows = (await db.scalars(select(CampaignSnapshot).order_by(CampaignSnapshot.version.desc()))).all()
    assert sorted(row.version for row in rows) == [-2, -1] and all(row.purpose == "ask" for row in rows)


@pytest.mark.invariant
async def test_ask_rows_do_not_change_latest_freeze_or_recompute(db, team):
    await _ask(db, team)
    assert await snapshots.latest(db, team.campaign.id) is None  # an ask is not a frozen version
    with pytest.raises(campaigns.CampaignError) as error:
        await snapshots.recompute(db, team.campaign, _client(), actor=OPERATOR)
    assert error.value.code == "campaign_snapshot_not_frozen"
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=T0 + timedelta(days=10))
    final = await snapshots.latest(db, team.campaign.id)
    assert (final.version, final.purpose) == (1, "final")
    again = await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM)  # idempotent
    assert again is not None and (await db.scalar(select(func.count()).select_from(CampaignSnapshot).where(
        CampaignSnapshot.purpose == "final"))) == 1
    await snapshots.recompute(db, team.campaign, _client(), actor=OPERATOR, as_of=T0 + timedelta(days=11))
    assert (await snapshots.latest(db, team.campaign.id)).version == 2


@pytest.mark.invariant
async def test_concurrent_freezes_with_ask_rows_present_store_one_final_version(db, team):
    await _ask(db, team)
    maker = async_sessionmaker(db.bind, expire_on_commit=False)

    async def freeze():
        async with maker() as session:
            campaign = await campaigns.current(session, team.world.team)
            return await snapshots.freeze(session, campaign, _client(), actor=SYSTEM, as_of=T0 + timedelta(days=10))

    await asyncio.gather(freeze(), freeze())
    assert (await db.scalar(select(func.count()).select_from(CampaignSnapshot).where(
        CampaignSnapshot.purpose == "final"))) == 1


@pytest.mark.invariant
async def test_the_campaign_list_reads_only_final_versions(db, team):
    from app.services.factory_campaign_list_service import campaign_list
    await _ask(db, team)
    row = (await campaign_list(db, team_id=None, scope_id=None, status="all", limit=10, cursor=None)).campaigns[0]
    assert row.source is None  # an ask row is not a frozen source of counts


# Stale: the current version id differs
@pytest.mark.invariant
async def test_an_ask_is_current_until_the_records_change_then_stale_by_version_id(db, team):
    view = await _ask(db, team)
    listed = (await _list(db, team))[0]
    assert (listed.stale, listed.version_changed, listed.state) == (False, False, "known")
    assert listed.current_version_id == view.referenced_version_id
    await _record_changes(db, team.world)
    listed = (await _list(db, team))[0]
    assert (listed.stale, listed.version_changed, listed.current_version_id) == (True, True, None)
    assert listed.metrics_unchanged is None  # no current version to compare with


@pytest.mark.invariant
async def test_a_new_frozen_version_is_stale_and_metrics_unchanged_is_detail_only(db, team):
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=T0 + timedelta(days=10))
    await _ask(db, team)
    await snapshots.recompute(db, team.campaign, _client(), actor=OPERATOR, as_of=CUTOFF, observed_at=CUTOFF)
    same = (await _list(db, team))[0]
    assert (same.stale, same.version_changed, same.metrics_unchanged) == (True, True, True)  # same numbers, still stale
    await snapshots.recompute(db, team.campaign, FakeGithub(labelled={"a1": [_issue("a1", 1)]}), actor=OPERATOR,
                              as_of=CUTOFF, observed_at=CUTOFF)
    changed = (await _list(db, team))[0]
    assert (changed.stale, changed.metrics_unchanged) == (True, False)


@pytest.mark.invariant
async def test_missing_evidence_is_unknown_never_current(db, team):
    view = await _ask(db, team)
    await db.execute(text("UPDATE campaign_snapshots SET fingerprint = NULL"))
    await db.commit()
    listed = (await _list(db, team))[0]
    assert (listed.state, listed.stale) == ("unknown", None) and listed.unknown_reason == "no_fingerprint"
    assert listed.id == view.id


# V1 review 128: the version on the stored reply, the live measurements, the link, the numbers, the digest
@pytest.mark.invariant
async def test_the_stored_reply_carries_the_root_version_and_the_sender_cannot_name_another(db, team):
    view = await _ask(db, team)
    await mail.send_message(db, MailMessageCreate(kind="answer", thread_root_id=view.id, sender_member_id=team.leader.id,
                                                  body_markdown="Mine.", payload={"snapshot_version_id": 999999}))
    reply = (await db.scalars(select(MailMessage).where(MailMessage.thread_root_id == view.id))).one()
    assert reply.payload["snapshot_version_id"] == view.referenced_version_id
    assert (await _list(db, team))[0].reply.snapshot_version_id == view.referenced_version_id


@pytest.mark.invariant
async def test_a_reply_that_stores_no_version_does_not_attach(db, team):
    view = await _ask(db, team)
    db.add(MailMessage(kind="answer", thread_root_id=view.id, sender_type="member", sender_member_id=team.leader.id,
                       audience_type="member", audience_id=str(team.leader.id), body_markdown="No version."))
    await db.commit()
    listed = (await _list(db, team))[0]
    assert (listed.status, listed.reply) == ("open", None)


@pytest.mark.invariant
async def test_a_reply_that_stores_another_version_does_not_attach(db, team):
    view = await _ask(db, team)
    db.add(MailMessage(kind="answer", thread_root_id=view.id, sender_type="member", sender_member_id=team.leader.id,
                       audience_type="member", audience_id=str(team.leader.id), body_markdown="Other version.",
                       payload={"snapshot_version_id": view.referenced_version_id + 1}))
    await db.commit()
    assert (await _list(db, team))[0].status == "open"


@pytest.mark.invariant
async def test_a_second_labelled_issue_makes_a_new_version_and_the_old_ask_stale(db, team):
    first = await _ask(db, team)
    grown = _client()
    grown.labelled["a1"].append(_issue("a1", 4))
    assert (await _list(db, team, grown))[0].stale is True  # the live membership moved: no version holds it yet
    second = await _ask(db, team, "supervisor", client=grown)
    assert second.referenced_version_id != first.referenced_version_id
    row = await db.get(CampaignSnapshot, second.referenced_version_id)
    assert next(m for m in row.payload["metrics"] if m["name"] == "issues_in_scope")["value"] == 2
    views = {v.id: v for v in await _list(db, team, grown)}
    assert (views[second.id].stale, views[first.id].stale) == (False, True)
    assert views[first.id].current_version_id == second.referenced_version_id


async def _audit_event(db, preset_id, key):
    await audit.record_event(db, event_kind="policy_change", source="agent_teams.update_github_scope", occurred_at=T0,
                             actor=OPERATOR, action_outcome="applied", team_preset_id=preset_id, team_context_key=key)
    await db.commit()


@pytest.mark.invariant
async def test_an_audit_event_of_another_team_leaves_the_ask_current_and_its_own_team_event_does_not(db, team):
    await _ask(db, team)
    await _audit_event(db, team.world.other, await audit.current_context_key(db, "team", team.world.other))
    listed = (await _list(db, team))[0]
    assert (listed.stale, listed.state) == (False, "known")  # another team's record never moves this campaign
    again = await _ask(db, team, "supervisor")
    assert again.referenced_version_id == listed.referenced_version_id  # and its version is reused
    await _audit_event(db, team.world.team, team.campaign.team_context_key)
    assert (await _list(db, team))[0].stale is True  # this team's own event does


@pytest.mark.invariant
async def test_a_membership_that_cannot_be_read_is_unknown_and_never_reused_as_current(db, team):
    view = await _ask(db, team)
    broken = _client(broken={"a2"})
    listed = (await _list(db, team, broken))[0]
    assert (listed.state, listed.stale, listed.current_version_id) == ("unknown", None, None)
    assert listed.unknown_reason == "membership_incomplete"
    assert (await _list(db, team, None))[0].unknown_reason is None  # a good client reads it (the control)
    assert (await asks.list_asks(db, team.campaign))[0].unknown_reason == "membership_not_read"
    other = await _ask(db, team, "supervisor", client=broken)  # a new version, marked incomplete
    row = await db.get(CampaignSnapshot, other.referenced_version_id)
    assert other.referenced_version_id != view.referenced_version_id and row.fingerprint.startswith("incomplete:")
    third = await _ask(db, team, "verifier", team.v1, client=broken, acknowledge_verifier_warning=True)
    assert third.referenced_version_id != other.referenced_version_id  # an unreadable membership is never reused
    views = {v.id: v for v in await _list(db, team)}
    assert views[other.id].stale is True and views[other.id].state == "known"  # read again: stale, not current


@pytest.mark.invariant
async def test_the_link_names_the_version_and_the_request_carries_it(db, team):
    one = await _ask(db, team)
    await _record_changes(db, team.world)
    two = await _ask(db, team, "supervisor")
    assert one.page_link != two.page_link
    for view in (one, two):
        assert view.page_link == f"/insights/retrospectives/{team.campaign.id}?version={view.referenced_version_id}"
        assert view.page_link in (await db.get(MailMessage, view.id)).body_markdown


def _went(**changes):
    went = {"items": 2, "attempts": 5, "unknown_items": 1, "coverage": "partial", "group_coverage": {"process": "full"},
            "stages": [{"group": "process", "stage": "review", "actor": "member:7", "share_seconds": 600.0,
                        "wall_seconds": 900.0, "attempts": 4, "coverage": "full"},
                       {"group": "process", "stage": "required_check", "actor": "ci", "share_seconds": 50.0,
                        "wall_seconds": 50.0, "attempts": 5, "coverage": "full"}]}
    return {**went, **changes}


@pytest.mark.invariant
async def test_a_verifier_request_lists_the_recorded_review_and_rework_first_with_counts_and_coverage(db, team):
    payload = {"metrics": [{"name": "issues_in_scope", "value": 3, "counting_unit": "issue", "coverage": "full",
                            "sample_count": 3}], "time_went": _went()}
    lines = asks._numbers(payload, "verifier").splitlines()
    assert lines[0] == "- Review time: 600 s of item time, 900 s of its own time (coverage full, 4 samples)"
    assert lines[1] == "- Rework: 3 attempts beyond the first, 5 attempts over 2 items (coverage partial, 1 items unknown)"
    # #1565: an older version has no changes-required count, and says so; the key numbers follow the metrics
    assert lines[2] == "- Changes-required verdicts: not recorded in this version"
    assert lines[3].startswith("- issues_in_scope: 3 issue")
    assert asks._numbers(payload, "leader").splitlines()[0].startswith("- issues_in_scope")  # only the verifier's
    none = asks._numbers({"metrics": [], "time_went": _went(stages=[], attempts=0, items=0)}, "verifier")
    assert "Review time: unknown, no review recorded" in none and "Rework: unknown, no attempt recorded" in none
    assert "not recorded in this version" in asks._numbers({"metrics": []}, "verifier")  # an older version
    view = await _ask(db, team, "verifier", team.v1, acknowledge_verifier_warning=True)
    body = (await db.get(MailMessage, view.id)).body_markdown
    assert body.index("- Review time:") < body.index("- issues_in_scope:") and "- Rework:" in body


@pytest.mark.invariant
async def test_every_request_carries_item_time_the_time_split_and_hand_merges(db, team):
    """#1565 audit A1, A2: the key numbers an agent answers from, with their counts and coverage; a verifier's rework
    counts the changes-required verdicts, most of this factory's rework (a new head inside one attempt)."""
    went = _went(changes_required=4, total_seconds=1000.0, unaccounted_seconds=100.0,
                 groups={"waiting": 200.0, "process": 650.0, "active": 50.0})
    payload = {"metrics": [{"name": "merged", "value": 2, "counting_unit": "issue", "coverage": "full",
                            "sample_count": 2}], "time_went": went,
               "item_time": {"coverage": "partial", "bands": [
                   {"band": "0-100", "items": 2, "timed": 2, "median_seconds": 1800.0, "p85_seconds": 3600.0},
                   {"band": "101-400", "items": 0, "timed": 0, "median_seconds": None, "p85_seconds": None},
                   {"band": "unknown", "items": 1, "timed": 0, "median_seconds": None, "p85_seconds": None}]},
               "friction": {"hand_merges": {"value": 0, "sample_count": 2, "unknown_count": 1, "coverage": "partial"}}}
    verifier = asks._numbers(payload, "verifier").splitlines()
    assert verifier[2] == "- Changes-required verdicts: 4 on 2 items, head and revision reviews (coverage full)"
    for role in ("leader", "supervisor", "verifier"):
        lines = asks._numbers(payload, role).splitlines()
        assert lines[-3:] == [
            "- Item time (first dispatch to merge): 0-100 lines median 1800 s, p85 3600 s, 2 of 2 timed; unknown "
            "lines median unknown, p85 unknown, 0 of 1 timed (coverage partial)",
            "- Where the time went: waiting 20%, process 65%, active 5%, unaccounted 10% of 1000 s (coverage partial)",
            "- Hand merges: 0 of 2 classified merges (coverage partial, 1 unknown)"]
    older = asks._numbers({"metrics": payload["metrics"]}, "leader")
    assert "Item time: not recorded in this version" in older and "Hand merges: not recorded" in older


@pytest.mark.invariant
async def test_a_snapshot_counts_the_changes_required_verdicts_of_its_attempts(db, team):
    """#1565 audit A2: the snapshot carries the verdict count the verifier's rework line reads."""
    from app.services.retro_attempt_collector import CollectedAttempt
    from app.services.retro_stage_engine import AttemptWindow

    window = AttemptWindow(T0, T0 + timedelta(hours=1))
    collected = snapshots.retro_attempt_collector.TeamAttempts(
        attempts=[CollectedAttempt(1, "k1", T0, window, changes_required=2),
                  CollectedAttempt(2, "k2", T0, window, changes_required=1)],
        item_identity={1: ("o/a1", 1), 2: ("o/a1", 2)})
    went, *_ = await snapshots._time_went(db, team.campaign, [("o/a1", 1), ("o/a1", 2)], (), T0 + timedelta(hours=2),
                                          [], collected=collected)
    assert went.changes_required == 3


@pytest.mark.invariant
async def test_metrics_unchanged_compares_the_repository_counts_too(db, team):
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=T0 + timedelta(days=10))
    await _ask(db, team)
    moved = FakeGithub(labelled={"a1": [_issue("a1", 2, state="closed")],
                                 "a2": [_issue("a2", 3, state="closed"), _issue("a2", 1)]})
    await snapshots.recompute(db, team.campaign, moved, actor=OPERATOR, as_of=CUTOFF, observed_at=CUTOFF)
    first, second = (await db.scalars(select(CampaignSnapshot).order_by(CampaignSnapshot.version))).all()
    scope = lambda row: next(m for m in row.payload["metrics"] if m["name"] == "issues_in_scope")  # noqa: E731
    assert scope(first)["value"] == scope(second)["value"] == 1  # the totals match
    assert [r["issues"] for r in first.payload["repositories"]] != [r["issues"] for r in second.payload["repositories"]]
    assert (await _list(db, team, moved))[0].metrics_unchanged is False


@pytest.mark.invariant
async def test_a_finished_campaign_with_no_final_version_is_unknown_with_a_reason(db, team):
    view = await _ask(db, team)
    team.campaign.status = "finished"
    await db.commit()
    listed = (await _list(db, team))[0]
    assert (listed.state, listed.stale, listed.current_version_id) == ("unknown", None, None)
    assert listed.unknown_reason == "final_version_missing" and listed.id == view.id


# V1 review 129: the version identity covers every input of the snapshot, from one membership observation
def _measure(row, name):
    return next(m for m in row.payload["metrics"] if m["name"] == name)


async def _recording(db):
    db.add(GithubRateLimitHistoryCoverage(id=1, started_at=T0 - timedelta(days=1)))
    await db.commit()


async def _rate_window(db):
    start = T0 + timedelta(days=1)
    db.add(GithubRateLimitWindow(source="core", window_reset_at=start + timedelta(hours=1),
                                 reset_at=start + timedelta(hours=1), started_at=start))
    await db.commit()


class Flapping(FakeGithub):
    """GitHub that answers with ``plans[n]`` on its n-th read of repository a1 (the last plan repeats)."""

    def __init__(self, plans, **kwargs):
        super().__init__(**kwargs)
        self.plans, self.reads = plans, 0

    async def list_label_issues(self, owner, repo, label):
        if repo != "a1":
            return await super().list_label_issues(owner, repo, label)
        plan = self.plans[min(self.reads, len(self.plans) - 1)]
        self.reads += 1
        if plan == "broken":
            raise GithubClientResponseError("unreadable")
        return [i for i in plan if label in {x["name"] for x in i["labels"]}]


@pytest.mark.invariant
async def test_a_labelled_issue_that_closes_makes_a_new_version(db, team):
    first = await _ask(db, team)
    closed = _client()
    closed.labelled["a1"][0]["state"] = "closed"  # the same repository, number and label: only the state moved
    assert (await _list(db, team, closed))[0].stale is True
    second = await _ask(db, team, "supervisor", client=closed)
    assert second.referenced_version_id != first.referenced_version_id
    before = await db.get(CampaignSnapshot, first.referenced_version_id)
    after = await db.get(CampaignSnapshot, second.referenced_version_id)
    assert _measure(before, "closed_without_delivery") != _measure(after, "closed_without_delivery")
    assert (await _ask(db, team, "verifier", team.v1, client=closed, acknowledge_verifier_warning=True)
            ).referenced_version_id == second.referenced_version_id  # and unchanged records reuse it


@pytest.mark.invariant
async def test_a_recorded_rate_limit_window_makes_a_new_version(db, team):
    await _recording(db)
    first = await _ask(db, team)
    assert _measure(await db.get(CampaignSnapshot, first.referenced_version_id), "rate_limited_seconds")["value"] == 0
    await _rate_window(db)  # no audit event: the recorder wrote it
    assert (await _list(db, team))[0].stale is True
    second = await _ask(db, team, "supervisor")
    assert second.referenced_version_id != first.referenced_version_id
    assert _measure(await db.get(CampaignSnapshot, second.referenced_version_id), "rate_limited_seconds")["value"] == 3600


@pytest.mark.invariant
async def test_the_payload_and_its_identity_come_from_one_membership_observation(db, team):
    small = [_issue("a1", 1)]
    big = [_issue("a1", 1), _issue("a1", 5), _issue("a1", 6)]
    github = Flapping([small, big, small], labelled={"a2": [_issue("a2", 3, state="closed")]})
    first = await _ask(db, team, client=github)  # one read: the first answer
    row = await db.get(CampaignSnapshot, first.referenced_version_id)
    assert _measure(row, "issues_in_scope")["value"] == 1 and github.reads == 1 + 1  # the view reads once more
    again = await _ask(db, team, "supervisor", client=github)  # membership is back at the first answer
    assert again.referenced_version_id == first.referenced_version_id  # the stored payload says what the identity says
    assert _measure(await db.get(CampaignSnapshot, again.referenced_version_id), "issues_in_scope")["value"] == 1


@pytest.mark.invariant
async def test_an_incomplete_observation_is_never_stored_as_complete(db, team):
    github = Flapping(["broken", [_issue("a1", 1)]], labelled={"a2": [_issue("a2", 3, state="closed")]})
    first = await _ask(db, team, client=github)
    row = await db.get(CampaignSnapshot, first.referenced_version_id)
    assert row.fingerprint.startswith("incomplete:") and _measure(row, "issues_in_scope")["coverage"] != "full"
    later = await _ask(db, team, "supervisor", client=github)  # the next read is complete: a new, complete version
    assert later.referenced_version_id != first.referenced_version_id
    assert not (await db.get(CampaignSnapshot, later.referenced_version_id)).fingerprint.startswith("incomplete:")


@pytest.mark.parametrize("change,moves", [("closed", True), ("rate_window", True), ("new_issue", True),
                                          ("other_team_event", False)])
@pytest.mark.invariant
async def test_an_ask_makes_a_new_version_exactly_when_a_fresh_snapshot_differs(db, team, change, moves):
    await _recording(db)
    github = _client()
    first = await _ask(db, team, client=github)
    cutoff = T0 + timedelta(days=10)
    before = await snapshots.build_snapshot(db, team.campaign, github, as_of=cutoff, cached=False)
    if change == "closed":
        github.labelled["a1"][0]["state"] = "closed"
    elif change == "rate_window":
        await _rate_window(db)
    elif change == "new_issue":
        github.labelled["a1"].append(_issue("a1", 4))
    else:
        await _audit_event(db, team.world.other, await audit.current_context_key(db, "team", team.world.other))
    after = await snapshots.build_snapshot(db, team.campaign, github, as_of=cutoff, cached=False)
    differs = snapshots.metrics_digest(before.model_dump(mode="json")) != snapshots.metrics_digest(
        after.model_dump(mode="json"))
    assert differs is moves  # the table says which inputs a fresh snapshot sees
    second = await _ask(db, team, "supervisor", client=github)
    assert (second.referenced_version_id != first.referenced_version_id) is moves


# V1 review 130: times generated from the cutoff are not compared; recorded times are
def _payload(cutoff, *, marker=None, reason=None, window_start=None, recorded=None, others=()):
    """A snapshot payload as the comparison reads it, with the generated and the recorded times set by the caller."""
    iso = lambda value: value.isoformat()  # noqa: E731
    coverage = [{"measure": "rate_limit_windows", "started_at": iso(marker) if marker else None, "covered": True,
                 "reason": None}]
    coverage += [{"measure": name, "started_at": iso(started), "covered": True, "reason": None}
                 for name, started in others]  # the other recorders: each start is a recorded fact
    return {"campaign_id": 1, "as_of": iso(cutoff), "metrics": [{
                "name": "rate_limited_seconds", "value": None, "coverage": "unavailable", "sample_count": 0,
                "unknown_reasons": [reason(cutoff) if callable(reason) else reason or "recording_not_installed"]}],
            "recorded_coverage": coverage,
            "bottlenecks": {"last_four_hours": {"started_at": iso(window_start or cutoff - timedelta(hours=4)),
                                                "as_of": iso(cutoff), "unknown_reasons": []}},
            "flow": {"markers": [{"at": iso(recorded or T0)}]}}


def _digest(payload):
    return snapshots.metrics_digest(payload)


@pytest.mark.parametrize("recorder", [False, True])
@pytest.mark.invariant
async def test_a_freeze_with_no_new_record_leaves_the_measurements_unchanged_but_the_ask_stale(db, team, recorder):
    if recorder:
        await _recording(db)
    view = await _ask(db, team)
    asked = await db.get(CampaignSnapshot, view.referenced_version_id)
    later = datetime.fromisoformat(asked.payload["as_of"]) + timedelta(seconds=1)
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=later)
    listed = (await _list(db, team))[0]
    assert (listed.stale, listed.version_changed, listed.metrics_unchanged) == (True, True, True)


@pytest.mark.invariant
def test_the_end_of_a_generated_coverage_window_is_not_compared():
    first, second = T0 + timedelta(days=10), T0 + timedelta(days=10, seconds=1)
    unmarked = lambda cut: f"{T0.isoformat()}/{cut.isoformat()}: no forward-coverage marker is installed"  # noqa: E731
    assert _digest(_payload(first, reason=unmarked)) == _digest(_payload(second, reason=unmarked))
    # the unavailable form: the recording marker is later than the cutoff
    late = T0 + timedelta(days=20)
    after = lambda cut: f"{T0.isoformat()}/{cut.isoformat()}: before instrumentation start"  # noqa: E731
    assert _digest(_payload(first, marker=late, reason=after)) == _digest(_payload(second, marker=late, reason=after))


@pytest.mark.invariant
def test_the_start_of_the_rolling_four_hour_window_is_not_compared_and_the_campaign_start_is():
    first, second = T0 + timedelta(days=10), T0 + timedelta(days=10, seconds=1)
    assert _digest(_payload(first)) == _digest(_payload(second))  # as_of minus four hours moves with the cutoff
    other = _payload(first)
    other["started_at"], other["bottlenecks"]["whole_campaign"] = T0.isoformat(), {"started_at": T0.isoformat()}
    moved = _payload(first)
    moved["started_at"], moved["bottlenecks"]["whole_campaign"] = (T0 + timedelta(days=1)).isoformat(), {
        "started_at": (T0 + timedelta(days=1)).isoformat()}
    assert _digest(other) != _digest(moved)  # a recorded start is compared


@pytest.mark.invariant
def test_a_recorded_time_that_equals_the_cutoff_is_still_compared_when_it_moves():
    """A recorded time that equals the cutoff in both versions, and moves with the cutoff, is a real change."""
    cut, next_cut = T0 + timedelta(days=10), T0 + timedelta(days=10, seconds=1)
    # a recorded coverage start that equals the cutoff, then moves
    assert _digest(_payload(cut, marker=cut)) != _digest(_payload(next_cut, marker=next_cut))
    # a partial-form reason whose marker equals the cutoff: the text is a recorded fact and is kept
    partial = lambda end: lambda cutoff: f"{T0.isoformat()}/{end.isoformat()}: before instrumentation start"  # noqa: E731
    assert _digest(_payload(cut, marker=cut, reason=partial(cut))) != _digest(
        _payload(next_cut, marker=next_cut, reason=partial(next_cut)))
    # a recorded time elsewhere that equals the cutoff, then moves
    assert _digest(_payload(cut, recorded=cut)) != _digest(_payload(next_cut, recorded=next_cut))
    # a time in another string is never rewritten
    def note(cutoff):
        payload = _payload(cutoff)
        payload["metrics"][0]["unknown_reasons"] = [f"recorded at {cutoff.isoformat()}"]
        return payload
    assert _digest(note(cut)) != _digest(note(next_cut))
    # the same recorded time at both cutoffs is no change
    assert _digest(_payload(cut, marker=T0, recorded=T0)) == _digest(_payload(next_cut, marker=T0, recorded=T0))


@pytest.mark.parametrize("offset", [-1, 0, 1, 2])
@pytest.mark.invariant
def test_another_recorders_start_at_a_cutoff_does_not_change_how_the_rate_limit_text_reads(offset):
    """V1 review 131: two versions one second apart, the rate-limit recorder started after both, the check-run
    recorder started at the same moment in both. Only the rate-limit recorder decides how its text reads."""
    first, second = T0 + timedelta(days=10), T0 + timedelta(days=10, seconds=1)
    check_runs = first + timedelta(seconds=offset)  # one second before, at the first, at the second, one after the second
    rate_start = T0 + timedelta(days=20)
    reason = lambda cut: f"{T0.isoformat()}/{cut.isoformat()}: before instrumentation start"  # noqa: E731
    one = _payload(first, marker=rate_start, reason=reason, others=[("check_runs", check_runs)])
    two = _payload(second, marker=rate_start, reason=reason, others=[("check_runs", check_runs)])
    assert _digest(one) == _digest(two)
    # the check-run start is a recorded fact: when it differs between the versions, the measurements differ
    moved = _payload(second, marker=rate_start, reason=reason, others=[("check_runs", check_runs + timedelta(hours=1))])
    assert _digest(one) != _digest(moved)


@pytest.mark.invariant
def test_a_rate_limit_start_at_a_cutoff_is_a_recorded_fact_and_the_same_start_in_both_versions_is_no_change():
    first, second = T0 + timedelta(days=10), T0 + timedelta(days=10, seconds=1)
    partial = lambda cut: f"{T0.isoformat()}/{first.isoformat()}: before instrumentation start"  # noqa: E731
    one = _payload(first, marker=first, reason=partial)
    two = _payload(second, marker=first, reason=partial)  # the same recorded start (the first cutoff) in both
    assert _digest(one) == _digest(two)
    assert _digest(one) != _digest(_payload(second, marker=second, reason=lambda cut: f"{T0.isoformat()}/{second.isoformat()}: "
                                            "before instrumentation start"))  # a different start is a change


@pytest.mark.parametrize("offset", [-1, 0, 1, 2])
@pytest.mark.invariant
async def test_two_versions_one_second_apart_stay_unchanged_whenever_the_check_run_recorder_started(db, team, offset):
    """V1 review 131 end to end: the rate-limit recorder started after both cutoffs, so its measure is unavailable in
    both. The check-run recorder started one second before, at, or after the cutoffs."""
    first, second = CUTOFF, CUTOFF + timedelta(seconds=1)
    db.add(GithubRateLimitHistoryCoverage(id=1, started_at=CUTOFF + timedelta(days=5)))
    db.add(GithubCheckRunHistoryCoverage(id=1, started_at=first + timedelta(seconds=offset)))
    await db.commit()
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=first)
    await _ask(db, team)
    await snapshots.recompute(db, team.campaign, _client(), actor=OPERATOR, as_of=second, observed_at=second)
    listed = (await _list(db, team))[0]
    assert (listed.stale, listed.metrics_unchanged) == (True, True)


async def test_build_snapshot_gives_the_builder_a_membership_only_when_it_was_given_one(db, team, monkeypatch):
    """V1 verdict 485: callers and test doubles of ``_build`` take five arguments; an ask passes its observation too."""
    calls = []

    async def build(*args):
        calls.append(args)
        return snapshots.Snapshot(campaign_id=team.campaign.id, selector=team.campaign.selector, started_at=T0,
                                  as_of=CUTOFF, calculation_version=snapshots.CALCULATION_VERSION, metrics=[],
                                  recorded_coverage=[])

    monkeypatch.setattr(snapshots, "_build", build)
    await snapshots.build_snapshot(db, team.campaign, _client(), as_of=CUTOFF, observed_at=CUTOFF, cached=False)
    observed = object()
    await snapshots.build_snapshot(db, team.campaign, _client(), as_of=CUTOFF, observed_at=CUTOFF, membership=observed)
    assert [len(args) for args in calls] == [5, 6] and calls[1][5] is observed


@pytest.mark.invariant
async def test_a_recompute_whose_observation_is_later_than_the_cutoff_leaves_the_membership_unknown(db, team):
    await snapshots.freeze(db, team.campaign, _client(), actor=SYSTEM, as_of=CUTOFF)
    await snapshots.recompute(db, team.campaign, _client(), actor=OPERATOR, as_of=CUTOFF,
                              observed_at=CUTOFF + timedelta(days=3))
    final = await snapshots.latest(db, team.campaign.id)
    scope = _measure(final, "issues_in_scope")
    assert scope["value"] is None and "membership_read_after_cutoff" in " ".join(scope["unknown_reasons"])


# Wait counts and the lesson
@pytest.mark.invariant
async def test_asks_add_no_waits_on_a_decision(db, team):
    await _ask(db, team)
    await _ask(db, team, "supervisor")
    assert (await db.scalar(select(func.count()).select_from(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "mail_wait_started"))) == 0


@pytest.mark.invariant
async def test_a_lesson_is_recorded_once_on_an_answered_ask(db, team):
    view = await _ask(db, team)
    with pytest.raises(asks.AskError) as error:
        await asks.record_lesson(db, team.campaign, view.id, text="Too early.", actor=OPERATOR)
    assert error.value.code == "campaign_ask_not_answered"
    await _answer(db, view.id, team.leader)
    lesson = await asks.record_lesson(db, team.campaign, view.id, text="Batch the approvals.", actor=OPERATOR)
    assert lesson.lesson.text == "Batch the approvals." and lesson.lesson.snapshot_version_id == view.referenced_version_id
    with pytest.raises(asks.AskError) as error:
        await asks.record_lesson(db, team.campaign, view.id, text="Again.", actor=OPERATOR)
    assert error.value.code == "campaign_ask_lesson_recorded"
    assert (await _list(db, team))[0].lesson.text == "Batch the approvals."


# #1659 (SIMP-05): recording a lesson builds only that ask's view, which is the one the ask list shows
async def test_a_recorded_lesson_returns_the_listed_view_with_queries_that_do_not_grow_with_other_asks(db, team):
    statements = []
    engine = db.bind.sync_engine if hasattr(db.bind, "sync_engine") else db.bind
    listen = lambda *args: statements.append(args[2])  # noqa: E731

    async def counted(view, text):
        statements.clear()
        event.listen(engine, "before_cursor_execute", listen)
        try:
            lesson = await asks.record_lesson(db, team.campaign, view.id, text=text, actor=OPERATOR, client=_client())
        finally:
            event.remove(engine, "before_cursor_execute", listen)
        return lesson, len(statements)

    first = await _ask(db, team)
    await _answer(db, first.id, team.leader)
    lesson, alone = await counted(first, "Batch the approvals.")
    assert lesson == next(view for view in await _list(db, team) if view.id == first.id)
    second = await _ask(db, team, role="verifier", member=team.v1, acknowledge_verifier_warning=True)
    await _ask(db, team, role="verifier", member=team.v2, acknowledge_verifier_warning=True)
    await _ask(db, team, role="supervisor")
    await _answer(db, second.id, team.v1)
    lesson, crowded = await counted(second, "Review earlier.")
    assert lesson == next(view for view in await _list(db, team) if view.id == second.id)
    assert crowded == alone  # four asks in the campaign cost what one did


@pytest.mark.invariant
async def test_a_finished_campaign_without_a_frozen_version_refuses_asks(db, team):
    team.campaign.status = "finished"
    team.campaign.finished_at = T0 + timedelta(days=3)
    await db.commit()
    with pytest.raises(asks.AskError) as error:
        await _ask(db, team)
    assert error.value.code == "campaign_ask_not_available"


# The Mail rule that lets the asked agent answer a Director ask (amendment 1), and nothing wider
async def _root(db, *, payload, key, recipient, sender_member_id=None, sender_type="system"):
    root = MailMessage(kind="context_request", sender_type=sender_type, sender_member_id=sender_member_id,
                       recipient_member_id=recipient.id, audience_type="member", audience_id=str(recipient.id),
                       body_markdown="Question.", payload=payload, delivery_key=key, request_status="pending")
    db.add(root)
    await db.commit()
    return root


@pytest.mark.invariant
async def test_a_system_request_that_is_not_a_campaign_ask_still_refuses_an_answer(db, team):
    other_kind = await _root(db, payload={"kind": "something_else"}, key="campaign-ask:1:x:1", recipient=team.leader)
    no_prefix = await _root(db, payload={"kind": "campaign_ask"}, key="other:1", recipient=team.leader)
    for root in (other_kind, no_prefix):
        with pytest.raises(ValueError, match="would reach nobody"):
            await _answer(db, root.id, team.leader)


@pytest.mark.invariant
async def test_a_campaign_ask_with_a_member_sender_follows_the_old_rule_and_reaches_its_sender(db, team):
    root = await _root(db, payload={"kind": "campaign_ask"}, key="campaign-ask:1:x:1", recipient=team.leader,
                       sender_member_id=team.builder.id, sender_type="member")
    reply = await _answer(db, root.id, team.leader)
    receipts = (await db.scalars(select(MailReceipt).where(MailReceipt.message_id == reply.id))).all()
    assert [r.member_id for r in receipts] == [team.builder.id]


@pytest.mark.invariant
async def test_nobody_else_can_read_or_receive_a_reply_to_a_director_ask(db, team):
    view = await _ask(db, team)
    reply = await _answer(db, view.id, team.leader, "Private view.")
    assert (await db.scalars(select(MailReceipt).where(MailReceipt.message_id == reply.id))).all() == []
    for outsider in (team.v1, team.builder):
        with pytest.raises(PermissionError):  # a direct read of the thread
            await mail.require_member_thread(db, view.id, outsider.id)
        inbox = await mail.get_inbox(db, outsider.id)
        assert reply.id not in [message.id for message in inbox.messages]
    await mail.require_member_thread(db, view.id, team.leader.id)  # the asked member still can


@pytest.mark.invariant
async def test_a_supervisor_reply_reaches_no_member(db, team):
    view = await _ask(db, team, "supervisor")
    reply = await _supervisor_reply(db, view.id, team.actor)
    assert reply.recipients == []
    assert (await db.scalars(select(MailReceipt).where(MailReceipt.message_id == reply.message.id))).all() == []
    with pytest.raises(PermissionError):
        await mail.require_member_thread(db, view.id, team.leader.id)


# The routes
OPERATOR_KEY = "campaign-ask-operator-key"


@pytest_asyncio.fixture
async def client(db, monkeypatch):
    from app.api.v1 import campaign_asks as routes
    from app.config import settings
    from app.database import get_db
    from app.main import app

    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)
    monkeypatch.setattr(routes, "github_client", _client())

    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"X-Synth-City-Operator-Token": OPERATOR_KEY}) as c:
        yield c
    app.dependency_overrides.clear()


def _url(campaign, tail=""):
    return f"/api/v1/agent-teams/campaigns/{campaign.id}/asks{tail}"


@pytest.mark.invariant
async def test_ask_polls_share_membership_until_it_expires(client, db, team, monkeypatch):
    from app.api.v1 import campaign_asks as routes

    await _ask(db, team)
    github = routes.github_client
    now = 0.0
    monkeypatch.setattr(snapshots, "_clock", lambda: now)

    async def poll():
        response = await client.get(_url(team.campaign))
        assert response.status_code == 200
        return response.json()[0]

    assert (await poll())["stale"] is False
    assert github.read == ["a1", "a2"]
    now = 15.0
    assert (await poll())["stale"] is False
    await _record_changes(db, team.world)
    now = 29.0
    assert (await poll())["stale"] is True
    assert github.read == ["a1", "a2"]

    now = 30.0
    assert (await poll())["stale"] is True
    assert github.read == ["a1", "a2"] * 2
    github.broken.add("a2")
    for now in (60.0, 75.0):
        view = await poll()
        assert (view["state"], view["stale"], view["unknown_reason"]) == ("unknown", None, "membership_incomplete")
    assert github.read == ["a1", "a2"] * 3


@pytest.mark.invariant
async def test_ask_polls_isolate_concurrent_campaigns(client, db, team, monkeypatch):
    from app.api.v1 import campaign_asks as routes

    other = await db.get(AgentTeamPreset, team.world.other)
    leader_slot, _ = await _member(db, other.id, "L1", "leader", 0)
    other.leader_slot_id = leader_slot.id
    other_campaign = await campaigns.start(db, other.id, "label:v4.5", started_at=T0, actor=OPERATOR)
    github = routes.github_client
    github.labelled["b1"] = [_issue("b1", 9, labels=("v4.5",))]
    await _ask(db, team)
    assert (await client.post(_url(other_campaign), json={"role": "leader"})).status_code == 201
    github.broken.add("b1")
    monkeypatch.setattr(snapshots, "_clock", lambda: 0.0)

    lookups = []
    list_issues = github.list_label_issues

    async def observe_lookup(owner, repo, label):
        lookups.append((owner, repo, label))
        return await list_issues(owner, repo, label)

    monkeypatch.setattr(github, "list_label_issues", observe_lookup)
    for campaign, expected in ((team.campaign, ("known", False)), (other_campaign, ("unknown", None))) * 2:
        response = await client.get(_url(campaign))
        assert response.status_code == 200
        view = response.json()[0]
        assert (view["state"], view["stale"]) == expected
    assert lookups == [("o", "a1", "v4.4"), ("o", "a2", "v4.4"), ("o", "b1", "v4.5")]


@pytest.mark.invariant
async def test_ask_polls_isolate_a_successor_with_the_same_selector_and_start(client, db, team, monkeypatch):
    from app.api.v1 import campaign_asks as routes

    await _ask(db, team)
    monkeypatch.setattr(snapshots, "_clock", lambda: 0.0)
    response = await client.get(_url(team.campaign))
    assert response.status_code == 200 and response.json()[0]["stale"] is False
    team.campaign.status = "finished"
    team.campaign.finished_at = CUTOFF
    await db.commit()
    successor = await campaigns.start(db, team.world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    github = routes.github_client
    github.labelled["a1"].append(_issue("a1", 4))
    assert (await client.post(_url(successor), json={"role": "leader"})).status_code == 201

    github.read.clear()
    response = await client.get(_url(successor))
    assert response.status_code == 200 and response.json()[0]["stale"] is False
    assert github.read == ["a1", "a2"]


async def test_overlapping_ask_polls_share_one_membership_refresh(client, db, team, monkeypatch):
    from app.api.v1 import campaign_asks as routes
    from app.database import get_db
    from app.main import app

    await _ask(db, team)
    session = async_sessionmaker(db.bind, expire_on_commit=False)

    async def get_session():
        async with session() as request_db:
            yield request_db

    both_polling = asyncio.Barrier(2)
    live_identity = snapshots._live_identity

    async def observe_poll(*args, **kwargs):
        await both_polling.wait()
        return await live_identity(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_live_identity", observe_poll)
    url = _url(team.campaign)
    with monkeypatch.context() as patch:
        patch.setitem(app.dependency_overrides, get_db, get_session)
        responses = await asyncio.wait_for(asyncio.gather(client.get(url), client.get(url)), timeout=5)
    assert [(r.status_code, r.json()[0]["stale"]) for r in responses] == [(200, False)] * 2
    assert routes.github_client.read == ["a1", "a2"]


@pytest.mark.invariant
async def test_the_routes_ask_list_and_record_a_lesson(client, db, team):
    from app.main import app

    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-asks-route.json"
    route = json.loads(fixture.read_text(encoding="utf-8"))
    methods = app.openapi()["paths"].get(route["path"], {})
    assert route["method"].lower() in methods, f"{route['method']} {route['path']} is not registered"

    created = await client.post(_url(team.campaign), json={"role": "leader", "director_question": "Why?"})
    assert created.status_code == 201 and created.json()["status"] == "open"
    request_id = created.json()["id"]
    assert (await client.post(_url(team.campaign), json={"role": "leader"})).json()["detail"]["code"] == \
        "campaign_ask_open"
    assert (await client.post(_url(team.campaign, f"/{request_id}/lesson"), json={"text": "Early."})).json()[
        "detail"]["code"] == "campaign_ask_not_answered"
    await _answer(db, request_id, team.leader)
    lesson = await client.post(_url(team.campaign, f"/{request_id}/lesson"), json={"text": "Batch the approvals."})
    assert lesson.status_code == 200 and lesson.json()["lesson"]["text"] == "Batch the approvals."
    response = await client.request(route["method"], route["path"].format(campaign_id=team.campaign.id))
    assert response.status_code == 200
    listed = response.json()
    assert [(a["id"], a["status"], a["stale"]) for a in listed] == [(request_id, "answered", False)]
    assert listed[0]["lesson"]["text"] == "Batch the approvals."


async def test_the_frontend_create_route_is_registered_and_takes_the_body_that_the_frontend_sends(client, team):
    """#1535: the same fixture is checked by the frontend test against the requests the dialog sends."""
    from app.main import app

    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-ask-create-route.json"
    route = json.loads(fixture.read_text(encoding="utf-8"))
    methods = app.openapi()["paths"].get(route["path"], {})
    assert route["method"].lower() in methods, f"{route['method']} {route['path']} is not registered"

    campaign_id, preset_id = team.campaign.id, team.campaign.preset_id  # before any request: a commit expires the objects
    created = await client.request(route["method"], route["path"].format(campaign_id=campaign_id), json=route["body"])
    assert created.status_code == 201
    assert (created.json()["role"], created.json()["director_question"]) == (route["body"]["role"], route["body"]["director_question"])

    # The Supervisor Ask shows only for a bound team: the page reads the team summary for the binding (#1535).
    read = route["supervisor_read"]
    assert read["method"].lower() in app.openapi()["paths"].get(read["path"], {}), f"{read['method']} {read['path']} is not registered"
    summary = await client.request(read["method"], read["path"].format(preset_id=preset_id))
    assert summary.status_code == 200
    assert summary.json()["preset_id"] == preset_id and "supervisor_observation" in summary.json()


@pytest.mark.parametrize("role", ["leader", "supervisor", "verifier"])
@pytest.mark.invariant
async def test_bottleneck_evidence_travels_with_the_pinned_ask_and_its_reply(client, db, team, role):
    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-ask-create-route.json"
    route = json.loads(fixture.read_text(encoding="utf-8"))
    evidence = route["bottleneck_question"]
    stored = "\n".join([route["bottleneck_marker"], *(f"> {line}" for line in evidence.split("\n"))])
    campaign_id = team.campaign.id
    member = team.v1 if role == "verifier" else team.leader
    supervisor = team.actor
    body: dict[str, str | int | bool] = {"role": role, "director_question": stored}
    if role == "verifier":
        body.update(member_id=member.id, acknowledge_verifier_warning=True)
    url = route["path"].format(campaign_id=campaign_id)
    response = await client.request(route["method"], url, json=body)
    assert response.status_code == 201
    created = response.json()
    version_id = created["referenced_version_id"]
    assert created["director_question"] == stored
    assert created["page_link"] == f"/insights/retrospectives/{campaign_id}?version={version_id}"
    request = await db.get(MailMessage, created["id"])
    assert request.payload["snapshot_version_id"] == version_id and request.body_markdown.endswith(stored)
    read = await client.get(f"/api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}")
    assert read.status_code == 200 and read.json()["snapshot_version_id"] == version_id
    assert read.json()["snapshot"]["campaign_id"] == campaign_id

    judgement = "Batch the decision waits."
    if role == "supervisor":
        await _supervisor_reply(db, created["id"], supervisor, judgement)
    else:
        await _answer(db, created["id"], member, judgement)
    [view] = (await client.get(url)).json()
    assert (view["id"], view["status"], view["director_question"]) == (created["id"], "answered", stored)
    assert (view["reply"]["snapshot_version_id"], view["reply"]["body"]) == (version_id, judgement)


@pytest.mark.parametrize("ranking_changed", [False, True])
@pytest.mark.invariant
async def test_the_pin_records_the_whole_campaign_at_send_time(client, db, team, monkeypatch, ranking_changed):
    from app.api.v1 import campaign_asks as ask_routes, factory

    numbers = await _checked_items(db, team.world, ["github-actions"] * 5)
    github = FakeGithub(labelled={"a1": [_issue("a1", number, state="closed") for number in numbers]})
    monkeypatch.setattr(factory, "github_client", github)
    monkeypatch.setattr(ask_routes, "github_client", github)
    await db.commit()
    campaign_id = team.campaign.id
    snapshot_url = f"/api/v1/factory/campaigns/{campaign_id}/snapshot"
    # #2180: the route waits LIVE_RESPONSE_SECONDS (1 s) for a cold campaign's first build, then answers "building" with
    # no snapshot. A slow runner can exceed that, so the read gets a bounded route budget, as the health tests do.
    monkeypatch.setattr(snapshots, "LIVE_RESPONSE_SECONDS", 10.0)
    live = await client.get(snapshot_url)
    assert live.status_code == 200 and live.json()["source"] == "live"
    before = live.json()["snapshot"]["bottlenecks"]["whole_campaign"]
    [selected] = before["stages"]
    assert (selected["stage"], selected["items"], selected["credited_seconds"]) == ("required_check", 5, 18_000)
    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-ask-create-route.json"
    marker = json.loads(fixture.read_text(encoding="utf-8"))["bottleneck_marker"]
    stored = "\n".join([marker, "> Top bottleneck 1 of the live campaign page", f"> Window: {before['label']}",
                         f"> Actor: {selected['actor']}", f"> Items: {selected['items']}", "> Time: 5 h",
                         f"> Coverage: {selected['coverage']}"])
    if ranking_changed:
        await db.execute(update(GithubCheckRunHistory).values(check_name="new gate"))
        await db.commit()

    sent = await client.post(_url(team.campaign), json={"role": "leader", "director_question": stored})
    assert sent.status_code == 201 and sent.json()["director_question"] == stored
    pinned = await client.get(f"{snapshot_url}/versions/{sent.json()['referenced_version_id']}")
    assert pinned.status_code == 200
    [stage] = pinned.json()["snapshot"]["bottlenecks"]["whole_campaign"]["stages"]
    if ranking_changed:
        assert stage["actor"] != selected["actor"] and stage["actor"].endswith(":new gate")
    else:
        assert stage == selected


async def test_the_frontend_lesson_route_is_registered_and_takes_the_body_that_the_frontend_sends(client, db, team):
    """#1537: the same fixture is checked by the frontend test against the request that Record a lesson sends."""
    from app.main import app

    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-ask-lesson-route.json"
    route = json.loads(fixture.read_text(encoding="utf-8"))
    assert route["method"].lower() in app.openapi()["paths"].get(route["path"], {}), \
        f"{route['method']} {route['path']} is not registered"

    campaign_id, leader = team.campaign.id, team.leader  # before any request: a commit expires the objects
    request_id = (await client.post(_url(team.campaign), json={"role": "leader"})).json()["id"]
    await _answer(db, request_id, leader)
    recorded = await client.request(route["method"], route["path"].format(campaign_id=campaign_id, request_id=request_id),
                                    json=route["body"])
    assert recorded.status_code == 200 and recorded.json()["lesson"]["text"] == route["body"]["text"]


@pytest.mark.invariant
async def test_the_frontend_verifier_ask_contract(client, team):
    """#1536: the page lists verifiers from three reads and sends the verifier body. The fixture is the frontend test's too."""
    from app.main import app

    fixture = Path(__file__).resolve().parents[3] / "frontend/tests/fixtures/factory/campaign-ask-create-route.json"
    route = json.loads(fixture.read_text(encoding="utf-8"))
    paths = app.openapi()["paths"]
    for key in ("verifier_roster_read", "verifier_roles_read", "verifier_slots_read"):
        read = route[key]
        assert read["method"].lower() in paths.get(read["path"], {}), f"{read['method']} {read['path']} is not registered"

    campaign_id, preset_id, v1_id, v1_slot_id = team.campaign.id, team.campaign.preset_id, team.v1.id, team.v1.team_slot_id  # before any request
    roster = await client.get(route["verifier_roster_read"]["path"], params={"sync": "false"})
    assert roster.status_code == 200
    v1 = {member["id"]: member for member in roster.json()["members"]}[v1_id]
    # The page joins the member to its slot by these fields, as the endpoint does: the slot's role and enabled flag decide.
    assert v1["team_preset_id"] == preset_id and v1["display_name"] == "V1" and v1["team_slot_id"] == v1_slot_id
    slots = await client.get(route["verifier_slots_read"]["path"].format(preset_id=preset_id))
    assert slots.status_code == 200
    slot = {item["id"]: item for item in slots.json()["slots"]}[v1_slot_id]
    assert slot["role"] == " Verifier " and slot["enabled"] is True
    scopes = await client.get(route["verifier_roles_read"]["path"].format(preset_id=preset_id))
    assert scopes.status_code == 200 and isinstance(scopes.json()["scopes"], list)

    body, url = {**route["verifier_body"], "member_id": v1_id}, route["path"].format(campaign_id=campaign_id)
    warned = await client.post(url, json=body)  # the server raises the warning; the page shows its text and waits
    assert warned.status_code == 409 and warned.json()["detail"]["code"] == "campaign_ask_verifier_warning"
    sent = await client.post(url, json={**body, "acknowledge_verifier_warning": True})
    assert sent.status_code == 201 and sent.json()["role"] == "verifier" and sent.json()["agent_label"] == "V1"


@pytest.mark.invariant
async def test_the_verifier_warning_is_a_409_with_its_code_and_text(client, team):
    response = await client.post(_url(team.campaign), json={"role": "verifier", "member_id": team.v1.id})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "campaign_ask_verifier_warning"
    assert "takes the verifier from review" in response.json()["detail"]["message"]
    ok = await client.post(_url(team.campaign), json={"role": "verifier", "member_id": team.v1.id,
                                                      "acknowledge_verifier_warning": True})
    assert ok.status_code == 201


@pytest.mark.invariant
async def test_the_write_routes_need_the_operator_token_and_an_unknown_campaign_is_404(client, team):
    anonymous = httpx.AsyncClient(transport=client._transport, base_url="http://test")
    async with anonymous:
        assert (await anonymous.post(_url(team.campaign), json={"role": "leader"})).status_code in (401, 403)
    assert (await client.get("/api/v1/agent-teams/campaigns/9999/asks")).status_code == 404


# Upgrade: a database from before the columns
@pytest.mark.invariant
async def test_an_old_database_gets_the_columns_and_its_versions_read_as_final(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.database import Base, _sqlite_columns, _sqlite_migrate_snapshot_versions

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX uix_campaign_snapshots_ask"))
            await conn.execute(text("ALTER TABLE campaign_snapshots DROP COLUMN purpose"))
            await conn.execute(text("ALTER TABLE campaign_snapshots DROP COLUMN fingerprint"))
            await conn.execute(text(
                "INSERT INTO campaign_snapshots (campaign_id, version, calculation_version, payload, created_by,"
                " created_at) VALUES (1, 1, 'campaign-snapshot-v3', '{}', 'system', '2026-11-20 09:00:00')"))
            assert {"purpose", "fingerprint"}.isdisjoint(await _sqlite_columns(conn, "campaign_snapshots"))
            for _ in range(2):  # and the migration is repeatable
                await _sqlite_migrate_snapshot_versions(conn)
            assert {"purpose", "fingerprint"} <= await _sqlite_columns(conn, "campaign_snapshots")
            row = (await conn.execute(text("SELECT purpose, fingerprint FROM campaign_snapshots"))).one()
            assert tuple(row) == ("final", None)
            names = [r[1] for r in (await conn.execute(text("PRAGMA index_list(campaign_snapshots)"))).all()]
            assert "uix_campaign_snapshots_ask" in names
    finally:
        await engine.dispose()
