"""#1243: the Director adjusts a campaign's start (design §2), for a campaign created on upgrade or started by hand.

Director only: the operator key over the UI or the operator API, never a Mail session. The change is a compare-and-set
on the start the Director saw, for the team's active campaign in its current lifetime, with one audit event.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.database import (
    AgentTeamPreset,
    Campaign,
    CampaignUpgradeCoverage,
    FactoryAuditEvent,
    GithubCheckRunHistoryCoverage,
    GithubMergeAttemptCoverage,
    GithubRateLimitHistoryCoverage,
    GithubRateLimitWindow,
    GithubWorkItem,
    TeamGithubScope,
)
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import campaign_upgrade_service as upgrade
from app.services import factory_audit_service as audit
from app.services.github_client import github_client
from app.services.user_bootstrap import ensure_bootstrap_admin
from tests.agent_teams.test_campaign_record import FakeGithub, _issue
from tests.test_audit_via import SESSION_TOKEN, _session

pytestmark = pytest.mark.asyncio
OPERATOR_KEY = "campaign-start-test-operator-key"
T0 = datetime(2026, 11, 10, 9, 0, 0)
OPERATOR = audit.derive_actor(actor_kind="operator")


def _pragmas(connection, _record):
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=5000")


@pytest_asyncio.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'adjust.db'}")
    event.listen(engine.sync_engine, "connect", _pragmas)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_bootstrap_admin(conn)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db(maker):
    async with maker() as session:
        yield session


@pytest_asyncio.fixture
async def client(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", OPERATOR_KEY)

    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"X-Synth-City-Operator-Token": OPERATOR_KEY}) as c:
        yield c
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def team(db):
    preset = AgentTeamPreset(name="Campaign team", backlog_milestone="v4.4")
    db.add(preset)
    await db.flush()
    db.add(TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/private/r"))
    await db.commit()
    await campaigns.start(db, preset.id, "milestone:v4.4", started_at=T0, actor=OPERATOR)
    return preset.id


def _path(preset_id):
    return f"/api/v1/agent-teams/{preset_id}/campaign/start"


def _body(started_at, expected=T0):
    return {"started_at": started_at.isoformat(), "expected_started_at": expected.isoformat()}


async def _adjusted(maker):
    async with maker() as db:
        return (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "campaign_start_adjusted"))).all()


async def _start(maker, preset_id):
    async with maker() as db:
        return (await campaigns.current(db, preset_id)).started_at


async def _finish_previous(db, team):
    campaign = await campaigns.current(db, team)
    campaign.status = "finished"
    campaign.finished_at = T0 + timedelta(minutes=30)
    await db.commit()


async def _dispatch_item(db, scope, number, *, row_minute, audit_minutes=()):
    item = GithubWorkItem(
        scope_id=scope.id, issue_number=number, issue_title=f"Issue {number}",
        issue_url=f"https://github.com/o/{scope.repo_name}/issues/{number}", github_updated_at=T0,
        dispatched_at=T0 + timedelta(minutes=row_minute), dispatch_status="merged",
    )
    db.add(item)
    await db.flush()
    for minute in audit_minutes:
        await audit.record_event(
            db, event_kind="work_lifecycle", source="test.dispatch",
            occurred_at=T0 + timedelta(minutes=minute), actor=OPERATOR, item_id=item.id, scope_id=scope.id,
            action_outcome="applied", after_values={"dispatch_status": "dispatched"},
        )


def _preview_github(monkeypatch, *, members, broken=()):
    client = FakeGithub(
        milestones={repo: [{"title": "v4.4", "number": 1}] for repo in members},
        milestone_issues={(repo, 1): [_issue(repo, number, state="closed") for number in numbers]
                          for repo, numbers in members.items()},
        broken=broken,
    )
    monkeypatch.setattr(github_client, "list_milestones", client.list_milestones)
    monkeypatch.setattr(github_client, "list_milestone_issues", client.list_milestone_issues)
    return client


async def test_start_preview_offers_the_earliest_milestone_first_dispatch_after_the_last_finish(
    client, db, team, monkeypatch,
):
    await _finish_previous(db, team)
    db.add(Campaign(
        team_context_key=await audit.current_context_key(db, "team", team), preset_id=team,
        selector="milestone:older", status="finished",
        started_at=T0 - timedelta(hours=1), finished_at=T0 + timedelta(minutes=10),
    ))
    primary = await db.scalar(select(TeamGithubScope).where(TeamGithubScope.preset_id == team))
    docs = TeamGithubScope(preset_id=team, repo_owner="o", repo_name="docs", repo_path="/private/docs")
    another_team = AgentTeamPreset(name="Another team")
    db.add_all([docs, another_team])
    await db.flush()
    other = TeamGithubScope(preset_id=another_team.id, repo_owner="o", repo_name="other", repo_path="/private/other")
    db.add(other)
    await db.flush()

    await _dispatch_item(db, primary, 1, row_minute=31, audit_minutes=(20, 31))
    await _dispatch_item(db, primary, 2, row_minute=30)
    await _dispatch_item(db, primary, 3, row_minute=32)
    await _dispatch_item(db, docs, 4, row_minute=50, audit_minutes=(35, 50))
    await _dispatch_item(db, primary, 5, row_minute=45)
    await _dispatch_item(db, other, 6, row_minute=33)
    await db.commit()
    github = _preview_github(monkeypatch, members={"r": [1, 2, 5], "docs": [4], "other": [6]})

    response = await client.get(_path(team))

    assert response.status_code == 200
    assert response.json() == {"selectors": ["milestone:v4.4"], "first_dispatch": {
        "started_at": (T0 + timedelta(minutes=35)).replace(tzinfo=UTC).isoformat(),
        "source": "dispatch_audit",
    }}
    assert set(github.read) == {"r", "docs"}


@pytest.mark.parametrize("broken,issue_numbers", [(False, [1]), (False, [2]), (True, [1])])
async def test_start_preview_requires_readable_membership_for_a_legacy_dispatch(
    client, db, monkeypatch, broken, issue_numbers,
):
    team = AgentTeamPreset(name="First campaign", backlog_milestone="v4.4")
    db.add(team)
    await db.flush()
    scope = TeamGithubScope(preset_id=team.id, repo_owner="o", repo_name="r", repo_path="/private/r")
    db.add(scope)
    await db.flush()
    await _dispatch_item(db, scope, 1, row_minute=5)
    await db.commit()
    _preview_github(monkeypatch, members={"r": issue_numbers}, broken={"r"} if broken else ())

    response = await client.get(_path(team.id))

    assert response.status_code == 200
    assert response.json()["selectors"] == ["milestone:v4.4"]
    expected_offer = {
        "started_at": (T0 + timedelta(minutes=5)).replace(tzinfo=UTC).isoformat(), "source": "work_item",
    } if not broken and issue_numbers == [1] else None
    assert response.json().get("first_dispatch") == expected_offer


@pytest.mark.parametrize("selector,backdate", [("milestone:v4.4", True), ("label:project:next", False)])
async def test_the_director_can_start_the_next_campaign(client, db, team, selector, backdate, monkeypatch):
    await _finish_previous(db, team)
    if selector.startswith("label:"):
        preset = await db.get(AgentTeamPreset, team)
        preset.backlog_milestone = None
        preset.parent_issue_url = "https://github.com/o/r/issues/1"
        await db.commit()

        async def parent_issue(owner, repo, number):
            assert (owner, repo, number) == ("o", "r", 1)
            return {"labels": [{"name": "project:next"}]}

        monkeypatch.setattr(github_client, "get_issue", parent_issue)
    preview = await client.get(_path(team))
    assert preview.json() == {"selectors": [selector]}

    start = T0 + timedelta(hours=1)
    request = {"selector": selector, "confirm": "START"}
    if backdate:
        request["started_at"] = start.replace(tzinfo=UTC).isoformat()
        db.add(GithubRateLimitHistoryCoverage(id=1, started_at=T0))
        for began in (start - timedelta(minutes=10), start + timedelta(minutes=10)):
            reset = began + timedelta(minutes=3)
            db.add(GithubRateLimitWindow(source="test", started_at=began, window_reset_at=reset, reset_at=reset))
        await db.commit()
    before = datetime.now(UTC).replace(tzinfo=None)
    response = await client.post(_path(team).removesuffix("/start"), json=request)
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["selector"], body["status"], body["preset_id"]) == (selector, "active", team)
    campaign = await campaigns.current(db, team)
    assert campaign.id == body["campaign_id"] and campaign.started_at == datetime.fromisoformat(body["started_at"])
    if backdate:
        github = FakeGithub(milestones={"r": [{"title": "v4.4", "number": 1}]})
        snapshot = await snapshots.build_snapshot(db, campaign, github, as_of=before, cached=False)
        rate_limit = next(metric for metric in snapshot.metrics if metric.name == "rate_limited_seconds")
        assert (rate_limit.value, rate_limit.sample_count) == (180, 1)
        assert campaign.started_at == start
    else:
        assert before <= campaign.started_at <= datetime.now(UTC).replace(tzinfo=None)
    event_row = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "campaign_started",
        FactoryAuditEvent.correlation_id == f"campaign:{campaign.id}",
    ))).one()
    assert (event_row.actor_kind, event_row.action_outcome) == ("operator", "applied")
    assert campaign.started_at.isoformat() in event_row.sanitized_reason and selector in event_row.sanitized_reason


async def test_start_requires_the_director_key_direct_access_and_confirmation(client, db, team, tmp_path):
    await _finish_previous(db, team)
    create = _path(team).removesuffix("/start")
    request = {"selector": "label:next", "confirm": "START"}
    no_key = {"X-Synth-City-Operator-Token": ""}
    assert (await client.get(_path(team), headers=no_key)).status_code == 401
    assert (await client.post(create, json=request, headers=no_key)).status_code == 401
    refusal = await client.post(create, json={"selector": "label:next"})
    assert refusal.status_code == 400 and refusal.json()["detail"]["code"] == "director_confirmation_required"
    await _session(db, tmp_path)
    refusal = await client.post(create, json=request, headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert refusal.status_code == 403 and refusal.json()["detail"]["code"] == "director_action_not_via_mail"
    assert await campaigns.current(db, team) is None


async def test_start_refuses_future_times_invalid_selectors_and_open_campaigns(client, db, team):
    create = _path(team).removesuffix("/start")
    request = {"selector": "label:next", "confirm": "START"}
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    for changes, status, code in (
        ({"started_at": future}, 422, "campaign_start_in_future"),
        ({"selector": "label: "}, 422, "campaign_selector_invalid"),
        ({}, 409, "campaign_already_active"),
    ):
        response = await client.post(create, json={**request, **changes})
        assert (response.status_code, response.json()["detail"]) == (status, code)
    active = await campaigns.current(db, team)
    active.status = "finishing"
    await db.commit()
    response = await client.post(create, json=request)
    assert (response.status_code, response.json()["detail"]) == (409, "campaign_already_active")
    assert (await client.get(_path(team))).status_code == 409


async def test_concurrent_starts_create_one_campaign(client, db, maker, team, monkeypatch):
    await _finish_previous(db, team)

    async def separate_db():
        async with maker() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, separate_db)
    create = _path(team).removesuffix("/start")
    responses = await asyncio.gather(*(client.post(create, json={"selector": "label:next", "confirm": "START"})
                                       for _ in range(2)))
    assert sorted(response.status_code for response in responses) == [201, 409]
    refusal, = (response for response in responses if response.status_code == 409)
    assert refusal.json()["detail"] == "campaign_already_active"


async def test_the_director_adjusts_the_start_with_one_audit_event(client, maker, team):
    new = T0 - timedelta(days=2)
    response = await client.patch(_path(team), json=_body(new))
    assert response.status_code == 200, response.text
    assert response.json()["started_at"].startswith(new.isoformat())
    assert await _start(maker, team) == new
    (event_row,) = await _adjusted(maker)
    assert (event_row.actor_kind, event_row.action_outcome, event_row.team_preset_id) == ("operator", "applied", team)
    assert T0.isoformat() in event_row.sanitized_reason and new.isoformat() in event_row.sanitized_reason
    campaign_id = (await client.patch(_path(team), json=_body(new, new))).json()["campaign_id"]
    assert event_row.correlation_id == f"campaign:{campaign_id}"


async def test_selector_correction_requires_director_confirmation_and_preserves_a_pinned_snapshot(
    client, db, team, tmp_path,
):
    campaign = await campaigns.current(db, team)
    original = "milestone:v4.4"
    corrected = original + " -label:clients"
    url = f"/api/v1/agent-teams/campaigns/{campaign.id}/selector"
    request = {"selector": corrected, "expected_selector": original, "confirm": "CORRECT"}
    github = FakeGithub(
        milestones={"r": [{"number": 7, "title": "v4.4"}]},
        milestone_issues={("r", 7): [
            _issue("r", 1, labels=("clients",)), _issue("r", 2),
            _issue("r", 3, state="closed", labels=("clients",)), _issue("r", 4, state="closed"),
        ]},
    )
    pinned = await snapshots.ask_version(db, campaign, github)
    await db.commit()
    before = pinned.payload.copy()
    await _session(db, tmp_path)
    for headers, status, code in [
        ({"X-Synth-City-Operator-Token": ""}, 401, "operator_token_required"),
        ({"X-Synth-City-Session-Token": SESSION_TOKEN}, 403, "director_action_not_via_mail"),
    ]:
        refusal = await client.patch(url, json=request, headers=headers)
        assert refusal.status_code == status and code in refusal.text
    response = await client.patch(url, json=request | {"confirm": ""})
    assert response.status_code == 400 and "director_confirmation_required" in response.text
    response = await client.patch(url, json=request | {"selector": original + " -label:"})
    assert response.status_code == 422 and response.json()["detail"] == "campaign_selector_invalid"

    response = await client.patch(url, json=request)
    assert response.status_code == 200 and response.json()["selector"] == corrected
    refusal = await client.patch(url, json=request)
    assert refusal.status_code == 409 and refusal.json()["detail"] == "campaign_selector_changed"
    assert campaign.started_at == T0 and campaign.status == "active"
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "campaign_selector_adjusted",
    ))).all()
    (event_row,) = events
    assert (event_row.actor_kind, event_row.action_outcome, event_row.correlation_id) == (
        "operator", "applied", f"campaign:{campaign.id}",
    )
    assert original in event_row.sanitized_reason and corrected in event_row.sanitized_reason

    latest = await snapshots.ask_version(db, campaign, github)
    await db.refresh(pinned)
    assert pinned.payload == before and pinned.payload["selector"] == original
    assert latest.id != pinned.id and latest.payload["selector"] == corrected
    measures = ("issues_in_scope", "closed_without_delivery")
    for payload, count in [(pinned.payload, 2), (latest.payload, 1)]:
        assert {sample["name"]: sample["value"] for sample in payload["metrics"] if sample["name"] in measures} == {
            "issues_in_scope": count, "closed_without_delivery": count,
        }

    for status in ("finishing", "finished"):
        campaign.status = status
        await db.commit()
        refusal = await client.patch(url, json=request | {"expected_selector": corrected, "selector": original})
        assert refusal.status_code == 409 and refusal.json()["detail"] == "campaign_not_active"


@pytest.mark.parametrize("token,status,code", [
    (None, 401, "operator_token_required"), ("wrong-key", 401, "operator_token_invalid"),
], ids=["missing", "invalid"])
async def test_an_adjustment_without_the_operator_token_is_refused(client, maker, team, token, status, code):
    headers = {"X-Synth-City-Operator-Token": token} if token else {"X-Synth-City-Operator-Token": ""}
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1)), headers=headers)
    assert response.status_code == status and code in response.text
    assert await _start(maker, team) == T0
    assert await _adjusted(maker) == []


async def test_an_unconfigured_operator_token_refuses_the_adjustment(client, maker, team, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "")
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1)))
    assert response.status_code == 503 and "operator_token_unconfigured" in response.text
    assert await _start(maker, team) == T0


async def test_an_adjustment_from_a_mail_session_is_refused_and_audited(client, db, maker, team, tmp_path):
    await _session(db, tmp_path)
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1)),
                                  headers={"X-Synth-City-Session-Token": SESSION_TOKEN})
    assert response.status_code == 403 and response.json()["detail"]["code"] == "director_action_not_via_mail"
    assert await _start(maker, team) == T0
    assert await _adjusted(maker) == []
    async with maker() as other:
        refusal = await other.scalar(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "policy_change", FactoryAuditEvent.action_outcome == "rejected"))
    assert refusal.sanitized_reason == "director_action_not_via_mail" and refusal.via == "mail_tool"


async def test_a_stale_expected_start_is_refused(client, maker, team):
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1), expected=T0 + timedelta(hours=1)))
    assert response.status_code == 409 and response.json()["detail"] == "campaign_start_changed"
    assert await _start(maker, team) == T0
    assert await _adjusted(maker) == []


async def test_two_concurrent_adjustments_apply_one(maker, team):
    async def adjust(new):
        async with maker() as db:
            try:
                await campaigns.adjust_start(db, team, started_at=new, expected_started_at=T0, actor=OPERATOR)
                return "applied"
            except campaigns.CampaignError as error:
                return error.code

    outcomes = await asyncio.gather(adjust(T0 - timedelta(days=1)), adjust(T0 - timedelta(days=2)))
    assert sorted(outcomes) == ["applied", "campaign_start_changed"]
    assert len(await _adjusted(maker)) == 1
    assert await _start(maker, team) in {T0 - timedelta(days=1), T0 - timedelta(days=2)}


async def test_a_finishing_campaign_keeps_its_start(client, db, maker, team):
    campaign = await campaigns.current(db, team)
    campaign.status = "finishing"
    await db.commit()
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1)))
    assert response.status_code == 409 and response.json()["detail"] == "campaign_not_active"
    async with maker() as other:
        assert (await other.get(Campaign, campaign.id)).started_at == T0
    assert await _adjusted(maker) == []


async def test_a_future_start_is_refused(client, maker, team):
    response = await client.patch(_path(team), json=_body(datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)))
    assert response.status_code == 422 and response.json()["detail"] == "campaign_start_in_future"
    assert await _start(maker, team) == T0


async def test_another_lifetimes_campaign_is_not_adjusted(client, db, maker, team):
    """A team without an open campaign in its current lifetime has nothing to adjust, whatever its id held before."""
    other = AgentTeamPreset(name="No campaign")
    db.add(other)
    await db.commit()
    assert (await client.patch(_path(other.id), json=_body(T0 - timedelta(days=1)))).status_code == 404
    assert (await client.patch(_path(999999), json=_body(T0 - timedelta(days=1)))).status_code == 404
    assert await _start(maker, team) == T0


async def test_an_adjusted_start_after_coverage_becomes_covered(client, db, maker, team):
    boundary = T0 + timedelta(days=1)
    for model in (GithubCheckRunHistoryCoverage, GithubMergeAttemptCoverage, GithubRateLimitHistoryCoverage,
                  CampaignUpgradeCoverage):
        await db.merge(model(id=1, started_at=boundary))
    await db.commit()
    async with maker() as other:
        before = await upgrade.recorded_coverage(other, await campaigns.current(other, team))
    assert not any(c.covered for c in before)
    later = boundary + timedelta(hours=1)
    assert (await client.patch(_path(team), json=_body(later))).status_code == 200
    async with maker() as other:
        after = await upgrade.recorded_coverage(other, await campaigns.current(other, team))
    assert all(c.covered for c in after)


# V1 review 6078808159
async def test_a_team_retired_during_the_adjustment_keeps_its_campaign(client, maker, team, monkeypatch):
    """Retired and its id recreated between the lookup and the update: nothing changes."""
    from sqlalchemy import text

    real = campaigns.current

    async def current_then_retire(db, preset_id):
        found = await real(db, preset_id)
        async with maker() as other:
            await other.execute(text("DELETE FROM team_github_scopes WHERE preset_id = :team"), {"team": preset_id})
            await other.execute(text("DELETE FROM agent_team_presets WHERE id = :team"), {"team": preset_id})
            other.add(AgentTeamPreset(id=preset_id, name="Recreated"))
            await other.commit()
        return found

    monkeypatch.setattr(campaigns, "current", current_then_retire)
    response = await client.patch(_path(team), json=_body(T0 - timedelta(days=1)))
    assert response.status_code == 404 and response.json()["detail"] == "campaign_not_found"
    async with maker() as other:
        assert (await other.scalar(select(Campaign.started_at))) == T0
    assert await _adjusted(maker) == []


async def test_every_valid_adjustment_has_its_own_event(client, maker, team):
    earlier = T0 - timedelta(days=1)
    for new, expected in ((earlier, T0), (T0, earlier), (earlier, T0)):
        assert (await client.patch(_path(team), json=_body(new, expected))).status_code == 200
    assert len(await _adjusted(maker)) == 3
    assert await _start(maker, team) == earlier
