from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.external_agent_mail import submit_supervisor_campaign_pace
from app.config import settings
from app.models.database import (
    AgentTeamPreset, Campaign, CampaignPaceRequest, CampaignSnapshot, FactoryUser, MailExternalActor, MailMessage,
    UserSession,
)
from app.services import campaign_ask_service as asks
from app.services import campaign_finish_service as finish
from app.services import campaign_pace_service as pace
from app.services import campaign_snapshot_service as snapshots
from app.services import user_sessions
from app.services.agent_mail_service import ActorCredential
from app.services.agent_team_supervisor_service import supervisor_inbox
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.campaign_pace_catalog import Finding, Submission, figure_failures, quotable_figures
from app.services.user_sessions import create_session
from tests.agent_teams.test_campaign_asks import OPERATOR, T0, db, fresh_cache, team, world
from tests.agent_teams.test_campaign_record import FakeGithub

__all__ = ["db", "fresh_cache", "team", "world"]

pytestmark = pytest.mark.asyncio
NOW = T0 + timedelta(days=2)
QUEUE = "flow.queued.median_seconds"
UNKNOWN = "flow.queued.p85_seconds"
UNAVAILABLE = "item_time.bands[band=over-400].median_seconds"
RATE = "reviews.overall.first_pass_rate"


def _payload(campaign):
    return {
        "campaign_id": campaign.id, "selector": campaign.selector, "started_at": T0.isoformat(),
        "as_of": NOW.isoformat(), "calculation_version": snapshots.CALCULATION_VERSION,
        "metrics": [], "recorded_coverage": [],
        "flow": {"coverage": "partial", "merges": 7, "unknown_merges": 2, "weeks": [], "markers": [],
                 "marker_coverage": "full", "unknown_reasons": [],
                 "days": [{"day": "2026-11-21", "merges": 3, "partial": True}],
                 "queued": {"median_seconds": 542, "p85_seconds": None, "items": 5, "small_sample": True,
                            "open": 2, "unknown": 1, "coverage": "partial", "unknown_reasons": []}},
        "reviews": {"overall": {"items": 5, "rounds": {}, "median_rounds": 2, "first_pass_accepted": 3,
                                "first_pass_rate": 0.6, "causes": []},
                    "by_size": [], "coverage": "full", "unknown_reasons": []},
        "item_time": {"items": 1, "timed": 1, "coverage": "partial", "unknown_reasons": [],
                      "bands": [
                          {"band": "101-400", "items": 1, "timed": 1, "median_seconds": 550,
                           "p85_seconds": None, "small_sample": True, "coverage": "partial", "unknown_reasons": []},
                          {"band": "over-400", "items": 1, "timed": 1, "median_seconds": 800,
                           "p85_seconds": None, "small_sample": True, "coverage": "unavailable", "unknown_reasons": []},
                      ]},
        "untrusted": {"arbitrary_id": 123},
    }


def _quote(path=QUEUE, value="9.0", unit="minutes"):
    return {"path": path, "value": value, "unit": unit}


def _submission(*quotes, version=1, title="Queue", links=("#campaign-flow",)):
    return Submission(snapshot_version=version, findings=[
        Finding(title=title, figures=list(quotes) or [_quote()], reading="The **queue** slowed the handoff.", links=list(links)),
    ])


@pytest.mark.invariant
async def test_catalog_addresses_figures_by_key_and_uses_written_precision(db, team):
    figures = quotable_figures(_payload(team.campaign))
    assert figures["flow.days[day=2026-11-21].merges"].value == 3
    assert figures["item_time.bands[band=101-400].median_seconds"].coverage == "partial"
    assert figures[UNKNOWN].value is None and figures[QUEUE].sample_count == 5
    assert figures[UNAVAILABLE].coverage == "unavailable"
    assert figures[UNAVAILABLE].value is None
    assert "untrusted.arbitrary_id" not in figures
    # #2037: the catalog labels the paths it builds. A path it did not build, also one under a supported root, keeps its path.
    assert figures["item_time.bands[band=101-400].median_seconds"].label == "Item time, 101–400 lines: median"
    assert figures[QUEUE].label == "Flow, queued: median"
    stored = SimpleNamespace(snapshot_id=1, snapshot_version=1, author_role="leader", author_label="L1", answered_at=NOW,
                             findings=[{"figures": [{"path": QUEUE}, {"path": "friction.future_metric.value"}]}])
    shown = pace._summary(stored, None, pace._labels(figures))["findings"][0]["figures"]
    assert [figure["label"] for figure in shown] == ["Flow, queued: median", "friction.future_metric.value"]
    good = _submission(_quote(), _quote(RATE, "60.0", "percent"))
    assert figure_failures(good.findings, figures) == []
    bad = _submission(_quote(QUEUE, "9.00"), _quote(RATE, "60.1", "percent"))
    assert [row["path"] for row in figure_failures(bad.findings, figures)] == [QUEUE, RATE]


async def _asked(db, team, monkeypatch):
    """Finish the campaign and ask its Supervisor for the summary."""
    monkeypatch.setattr(pace, "_now", lambda: NOW)
    team.campaign.status, team.campaign.finished_at = "finished", NOW
    db.add(CampaignSnapshot(campaign_id=team.campaign.id, version=1, payload=_payload(team.campaign),
                            calculation_version=snapshots.CALCULATION_VERSION, created_by="operator"))
    await db.commit()
    await pace.ask_again(db, team.campaign.id, now=NOW)
    return await db.scalar(select(CampaignPaceRequest.mail_root_id))


@pytest.mark.invariant
async def test_a_session_that_expires_in_the_last_wait_submits_nothing(db, team, monkeypatch):
    monkeypatch.setattr(settings, "signin_required", True)
    campaign_id, actor_id = team.campaign.id, team.actor.id
    request_id = await _asked(db, team, monkeypatch)
    person = FactoryUser(display_name="Fixture person", role="admin")
    db.add(person)
    await db.flush()
    await create_session(db, person.id, "browser", None)
    session_id = await db.scalar(select(UserSession.id).where(UserSession.user_id == person.id))
    await db.execute(update(MailExternalActor).where(MailExternalActor.id == actor_id).values(
        browser_user_id=person.id, browser_session_id=session_id))
    await db.commit()
    flush = AsyncSession.flush

    async def waited_for_the_last_write(session, *args):
        await flush(session, *args)
        monkeypatch.setattr(user_sessions, "_utc_now", lambda: datetime.utcnow() + timedelta(days=8))

    async with async_sessionmaker(db.bind, expire_on_commit=False)() as mine:
        actor = await mine.get(MailExternalActor, actor_id)
        monkeypatch.setattr(AsyncSession, "flush", waited_for_the_last_write)
        with pytest.raises(HTTPException) as refused:
            await submit_supervisor_campaign_pace(request_id, _submission(), actor=actor, db=mine)
    assert (refused.value.status_code, refused.value.detail["code"]) == (403, "campaign_summary_wrong_author")
    async with async_sessionmaker(db.bind)() as other:
        view = await pace.read(other, campaign_id)
    assert (view["status"], view["pace_summary"]) == ("open", None)


@pytest.mark.invariant
@pytest.mark.parametrize("required", [True, False], ids=["sign-in required", "sign-in not required"])
@pytest.mark.parametrize("change", ["revoke", "rotate"])
async def test_a_credential_that_ends_in_flight_submits_only_without_required_sign_in(
    change, required, db, team, monkeypatch,
):
    monkeypatch.setattr(settings, "signin_required", required)
    campaign_id, actor_id = team.campaign.id, team.actor.id
    request_id = await _asked(db, team, monkeypatch)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    async def submit(during=None):
        async with sessions() as mine:
            actor = await mine.get(MailExternalActor, actor_id)  # let in
            if during is not None:
                async with sessions() as other:
                    await external_agent_mail_service.change_actor_credential(
                        other, actor_id, during, {"actor_kind": "operator", "actor_reference": "fixture"})
            return await submit_supervisor_campaign_pace(request_id, _submission(), actor=actor, db=mine)

    if required:
        with pytest.raises(HTTPException) as refused:
            await submit(change)
        assert (refused.value.status_code, refused.value.detail["code"]) == (403, "campaign_summary_wrong_author")
        assert (await pace.read(db, campaign_id))["pace_summary"] is None
        if change == "revoke":
            async with sessions.begin() as other:
                (await other.get(MailExternalActor, actor_id)).revoked_at = None
        change = None
    assert (await submit(change))["author_role"] == "supervisor"


@pytest.mark.invariant
async def test_bad_figures_never_store_and_only_the_pinned_author_can_submit(db, team):
    campaign, supervisor, credential = team.campaign, team.actor.id, ActorCredential.of(team.actor)
    member = SimpleNamespace(team_preset_id=team.world.team, team_slot_id=team.leader_slot.id, member_id=team.leader.id)
    campaign.status, campaign.finished_at = "finished", NOW
    version = CampaignSnapshot(campaign_id=campaign.id, version=1, payload=_payload(campaign),
                              calculation_version=snapshots.CALCULATION_VERSION, created_by="operator")
    db.add(version)
    await db.commit()
    campaign_id, snapshot_id = campaign.id, version.id
    assert (await pace.read(db, campaign_id))["status"] == "not_requested"
    with pytest.raises(asks.AskError, match="campaign_ask_pin_not_found"):
        await asks.read_pinned_snapshot(db, campaign_id, snapshot_id)
    await pace.ask_again(db, campaign_id, now=NOW)
    request = await db.scalar(select(CampaignPaceRequest))
    request_id = request.mail_root_id
    mail = await db.get(MailMessage, request_id)
    assert f"`{QUEUE}` = 542 seconds (partial, n=5)" in mail.body_markdown
    assert f"`{UNKNOWN}` = unknown" in mail.body_markdown
    assert (await asks.read_pinned_snapshot(db, campaign_id, snapshot_id)).snapshot_version == 1

    async def refused(code, request_data, *, actor=supervisor, session=None, key=request_id):
        with pytest.raises(pace.PaceError, match=f"^{code}$") as error:
            await pace.submit(db, key, request_data, actor_id=actor, credential=credential, session=session, now=NOW)
        await db.rollback()
        return error.value

    await refused("campaign_summary_request_not_found", _submission(), key=request_id + 100)
    await refused("campaign_summary_wrong_author", _submission(), actor=None, session=member)
    await refused("campaign_summary_wrong_author", _submission(), actor=supervisor + 10)
    await refused("campaign_summary_version_mismatch", _submission(version=2))
    await refused("campaign_summary_path_unknown", _submission(_quote("flow.days[0].merges", 3, "count")))
    await refused("campaign_summary_figure_unknown", _submission(_quote(UNKNOWN, 0, "seconds")))
    await refused("campaign_summary_figure_unknown", _submission(_quote(UNAVAILABLE, 800, "seconds")))
    rejection = await refused(
        "campaign_summary_figure_mismatch",
        _submission(_quote(QUEUE, "9.00"), _quote(QUEUE, 600, "seconds"), _quote(RATE, "61", "percent")),
    )
    assert [(row["path"], row["given"], row["recorded"]) for row in rejection.failures] == [
        (QUEUE, "9.00", 542), (QUEUE, 600, 542), (RATE, "61", 0.6),
    ]
    assert (await pace.read(db, campaign_id))["pace_summary"] is None
    await refused("campaign_summary_size_invalid", _submission(title="x" * 81))
    await refused("campaign_summary_anchor_unknown", _submission(links=("#another-page",)))
    good = _submission(_quote(), _quote(RATE, "60.0", "percent"))
    result = await pace.submit(db, request_id, good, actor_id=supervisor, credential=credential, now=NOW)
    assert result["findings"][0]["figures"][0]["coverage"] == "partial"
    assert result["findings"][0]["figures"][0]["label"] == "Flow, queued: median"
    assert await pace.submit(db, request_id, good, actor_id=supervisor, credential=credential, now=NOW) == result
    await refused("campaign_summary_already_recorded", _submission(title="Different"))


@pytest.mark.invariant
@pytest.mark.parametrize("role", ["supervisor", "leader", "no_author"])
async def test_freeze_delivery_retries_and_ask_again_keeps_pinned_history(db, team, monkeypatch, role):
    campaign_id = team.campaign.id
    preset = await db.get(AgentTeamPreset, team.world.team)
    if role != "supervisor":
        preset.supervisor_actor_id = None
    if role == "no_author":
        preset.leader_slot_id = None
    await db.commit()
    client = FakeGithub()
    build_snapshot = snapshots.build_snapshot
    daily_merges = 3

    async def build_with_daily_merges(*args, **kwargs):
        snapshot = await build_snapshot(*args, **kwargs)
        assert snapshot.flow is not None
        snapshot.flow.days = [snapshots.DayRow(day=T0.date(), merges=daily_merges, partial=True)]
        return snapshot

    monkeypatch.setattr(snapshots, "build_snapshot", build_with_daily_merges)
    await finish.start(db, campaign_id, client, actor=OPERATOR, expected_open_issues=[])
    await finish.freeze(db, campaign_id, actor=OPERATOR)
    await finish.freeze(db, campaign_id, actor=OPERATOR)
    request_id, snapshot_id = (await db.execute(select(CampaignPaceRequest.id, CampaignPaceRequest.snapshot_id))).one()
    assert (await pace.read(db, campaign_id))["status"] == "due"
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    if role == "no_author":
        assert await finish.poll_once(sessions) == 0
        assert (await pace.read(db, campaign_id))["status"] == "no_author"
        with pytest.raises(pace.PaceError, match="campaign_ask_role_unavailable"):
            await pace.ask_again(db, campaign_id)
        return

    async def failed_delivery(*args):
        raise RuntimeError("simulated Mail failure")

    with monkeypatch.context() as patch:
        patch.setattr(pace, "_deliver", failed_delivery)
        assert await finish.poll_once(sessions) == 1
    assert (await db.get(Campaign, campaign_id, populate_existing=True)).status == "finished"
    assert (await pace.read(db, campaign_id))["status"] == "due"
    assert await pace.poll_once(sessions, now=NOW) == 0
    assert await pace.poll_once(sessions, now=NOW) == 0
    opened = await db.get(CampaignPaceRequest, request_id, populate_existing=True)
    assert (opened.status, opened.author_role, opened.snapshot_id) == ("open", role, snapshot_id)
    root = await db.get(MailMessage, opened.mail_root_id)
    if role == "supervisor":
        assert root.id in [message.id for message in await supervisor_inbox(db, team.actor)]
        author = {"actor_id": team.actor.id, "credential": ActorCredential.of(team.actor)}
    else:
        assert root.recipient_member_id == team.leader.id
        author = {"session": SimpleNamespace(team_preset_id=team.world.team, team_slot_id=team.leader_slot.id,
                                             member_id=team.leader.id)}

    root_id = root.id
    path = f"flow.days[day={T0.date()}].merges"
    version = await db.get(CampaignSnapshot, snapshot_id)
    assert quotable_figures(version.payload)[path].value == 3

    # Recompute while the request is still open, then try the newly recorded value against version 1.
    daily_merges = 4
    recomputed = await snapshots.recompute(db, await db.get(Campaign, campaign_id), client, actor=OPERATOR)
    assert quotable_figures(recomputed.model_dump(mode="json"))[path].value == 4
    with pytest.raises(pace.PaceError, match="^campaign_summary_figure_mismatch$") as rejection:
        await pace.submit(db, root_id, _submission(_quote(path, 4, "count")), now=NOW, **author)
    assert [(row["path"], row["recorded"]) for row in rejection.value.failures] == [(path, 3)]
    await db.rollback()

    submission = _submission(_quote(path, 3, "count"))
    result = await pace.submit(db, root_id, submission, now=NOW, **author)
    assert result["snapshot_version"] == 1
    read = (await pace.read(db, campaign_id))["pace_summary"]
    assert read["stale"] is True
    assert read["findings"][0]["figures"][0]["label"] == "Flow, 2026-11-20: merges"  # #2037: also a read, not only the submit result
    assert (await pace.ask_again(db, campaign_id, now=NOW))["status"] == "open"
    old = await db.scalar(select(CampaignPaceRequest).where(CampaignPaceRequest.status == "open"))
    assert old.snapshot_version == 2
    old_id, old_root = old.id, old.mail_root_id
    await pace.ask_again(db, campaign_id, now=NOW)
    assert (await db.get(CampaignPaceRequest, old_id, populate_existing=True)).status == "closed"
    assert (await db.get(MailMessage, old_root, populate_existing=True)).request_status == "superseded"
    assert (await pace.read(db, campaign_id, version_id=snapshot_id))["pace_summary"]["snapshot_version"] == 1
    expiry = NOW + pace.REQUEST_TIME
    assert await pace.poll_once(sessions, now=expiry) == 0
    assert (await pace.read(db, campaign_id, now=expiry))["status"] == "closed"
    with pytest.raises(pace.PaceError, match="campaign_summary_request_closed"):
        await pace.submit(db, old_root, submission, now=expiry, **author)
