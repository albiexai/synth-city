"""S3c: what a managed Supervisor may read, only on the teams it acts for."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request, Response, WebSocketException
from sqlalchemy import update
from starlette.requests import HTTPConnection

from app.api.v1 import deps, factory_maintenance
from app.api.v1.read_authority import (
    READ_AUTHORITY, SUPERVISOR_READS, ActorReadIdentity, require_user_or_legacy_operator,
)
from app.models.database import Campaign, SupervisorSession
from app.services import factory_projection_service as projections
from app.services import supervisor_caller as caller
from tests.users.test_supervisor_caller import API, HEADERS
from tests.users.test_supervisor_caller import client as client
from tests.users.test_supervisor_caller import signin_config as signin_config
from tests.users.test_supervisor_caller import supervisor as supervisor
from tests.users.test_supervisor_caller import user_store as user_store
from tests.users.test_supervisor_writes_and_mail import teams as teams
from tests.users.test_user_sessions import issue_session
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
TARGETED = sorted(path for (_, path), targets in SUPERVISOR_READS.items() if targets != "filter")
REFUSED = (
    API + "/agent-bridge/token?target=fixture:0.0&purpose=attachment",
    API + "/agent-bridge/sessions/fixture:0.0/attachments",
    API + "/agent-bridge/sessions/fixture:0.0/preview",
    API + "/cc-bridge/sessions/fixture:0.0/preview",
)


def _on(path: str, team: dict) -> str:
    return path.format(**team)


async def test_every_listed_read_is_a_known_get_read():
    assert {method for method, _ in SUPERVISOR_READS} == {"GET"}
    assert SUPERVISOR_READS.keys() <= READ_AUTHORITY.keys()
    assert sorted(path for (_, path), targets in SUPERVISOR_READS.items() if targets == "filter") == [
        API + "/factory/campaigns", API + "/factory/work-items"]


@pytest.mark.parametrize("path", sorted(path for _, path in SUPERVISOR_READS))
async def test_each_listed_read_answers_on_an_acting_team(client, teams, path):
    response = await client.get(_on(path, teams[0]), headers=HEADERS)
    assert response.status_code == 200, (path, response.text)


@pytest.mark.parametrize("team", [1, 2], ids=["bound-undirected", "directed-unbound"])
@pytest.mark.parametrize("path", TARGETED)
async def test_each_targeted_read_is_refused_on_a_team_it_does_not_act_for(client, teams, path, team):
    assert refusal(await client.get(_on(path, teams[team]), headers=HEADERS)) == (403, "supervisor_team_not_acting")


async def test_lists_hold_only_acting_teams_even_after_an_admin_warmed_the_cache(client, teams, user_store):
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    async with user_store.begin() as db:  # team 12 can start a campaign, so the admin's list names it
        await db.execute(update(Campaign).where(Campaign.id == 62).values(status="finished", finished_at=Campaign.started_at))
    lists = (API + "/factory/work-items", API + "/factory/campaigns", API + "/factory/work-items?team_id=12")
    for path in lists:
        assert (await client.get(path, headers=admin)).status_code == 200
    items = (await client.get(lists[0], headers=HEADERS)).json()
    assert [(row["item"]["id"], row["team"]["id"]) for row in items["items"]] == [(51, 11)]
    assert items["total"] == 1
    campaigns = (await client.get(lists[1], headers=HEADERS)).json()
    assert [row["id"] for row in campaigns["campaigns"]] == [61] and campaigns["total"] == 1
    assert {team["id"] for team in campaigns["startable_teams"]} <= {11}
    assert refusal(await client.get(lists[2], headers=HEADERS)) == (403, "supervisor_team_not_acting")
    admin_items = (await client.get(lists[0], headers=admin)).json()
    assert sorted(row["item"]["id"] for row in admin_items["items"]) == [51, 52, 53]
    admin_campaigns = (await client.get(lists[1], headers=admin)).json()
    assert sorted(row["id"] for row in admin_campaigns["campaigns"]) == [61, 62, 63]
    assert 12 in {team["id"] for team in admin_campaigns["startable_teams"]}


LISTS = (API + "/factory/work-items", API + "/factory/campaigns")
FILTERS = {"team_id": "preset_id", "scope_id": "scope_id", "campaign_id": "campaign_id", "owner_slot_id": None}


async def _slot_ids(user_store):
    from sqlalchemy import select

    from app.models.database import AgentTeamSlot

    async with user_store() as db:
        return dict((await db.execute(select(AgentTeamSlot.preset_id, AgentTeamSlot.id))).all())


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("parameter", sorted(FILTERS))
async def test_list_filters_must_name_an_acting_team_before_the_list_resolves_them(
    client, teams, user_store, monkeypatch, path, parameter,
):
    from app.services.agent_team_campaign_service import agent_team_campaign_service

    async def empty_live_backlog(*_args, **_kwargs):
        return {}  # a live, empty backlog: no GitHub membership read

    monkeypatch.setattr(agent_team_campaign_service, "campaign_backlog", empty_live_backlog)
    slots = await _slot_ids(user_store)

    def value(team):
        return slots[team["preset_id"]] if FILTERS[parameter] is None else team[FILTERS[parameter]]

    acting = await client.get(path, params={parameter: value(teams[0])}, headers=HEADERS)
    assert acting.status_code == 200, acting.text

    def never(*_args, **_kwargs):
        pytest.fail("an out-of-scope filter reached the list")

    monkeypatch.setattr(projections, "validate_filters", never)
    monkeypatch.setattr(projections, "_campaign_work_scope", never)
    refused = [{parameter: value(teams[1])}, {parameter: value(teams[2])}, {parameter: 2**62},
               {parameter: "not-a-number"}, [(parameter, value(teams[0])), (parameter, value(teams[1]))]]
    for params in refused:
        assert refusal(await client.get(path, params=params, headers=HEADERS)) == (403, "supervisor_team_not_acting")


async def test_an_acting_teams_campaign_filter_returns_its_campaign(client, teams, monkeypatch):
    from app.services.agent_team_campaign_service import agent_team_campaign_service

    async def empty_live_backlog(*_args, **_kwargs):
        return {}  # a live, empty backlog: no GitHub membership read

    monkeypatch.setattr(agent_team_campaign_service, "campaign_backlog", empty_live_backlog)
    response = await client.get(API + "/factory/work-items", params={"campaign_id": 61}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["campaign"]["id"] == 61


async def test_warm_admin_cache_not_served_to_supervisor(client, teams, user_store):
    _, _, admin = await issue_session(user_store, "admin", role="admin")
    path = _on(API + "/factory/work-items/{item_id}", teams[0])
    warmed = await client.get(path, headers=admin)
    assert warmed.status_code == 200
    again = await client.get(path, headers={**HEADERS, "If-None-Match": warmed.headers["etag"]})
    assert again.status_code == 200 and again.headers["etag"] != warmed.headers["etag"]


async def test_after_stop_the_next_read_is_refused(client, teams, user_store):
    path = _on(API + "/agent-teams/presets/{preset_id}", teams[0])
    assert (await client.get(path, headers=HEADERS)).status_code == 200
    async with user_store.begin() as db:
        await db.execute(update(SupervisorSession).where(SupervisorSession.id == 101).values(state="stopped"))
    assert refusal(await client.get(path, headers=HEADERS)) == (403, "supervisor_pane_not_bound")


@pytest.mark.parametrize("path", REFUSED)
async def test_bridge_tickets_attachments_and_previews_are_refused(client, teams, path):
    assert refusal(await client.get(path, headers=HEADERS)) == (403, "supervisor_route_not_allowed")


@pytest.mark.parametrize("path", ["/agent-bridge/sessions/{target}/terminal", "/cc-bridge/sessions/{target}/terminal"])
async def test_terminal_websockets_are_refused(path):
    route = SimpleNamespace(path_format=API + path)
    connection = HTTPConnection({"type": "websocket", "route": route, "headers": [
        (b"x-synth-city-supervisor-session", b"101"), (b"host", b"127.0.0.1:8000")]})
    with pytest.raises(WebSocketException, match="supervisor_route_not_allowed"):
        await caller.supervisor_header_gate(connection)


def _marked(identity, *, supervisor_read: bool) -> Request:
    request = Request({"type": "http", "method": "GET", "headers": []})
    request.state.read_authority_identity = identity
    if supervisor_read:
        request.state.supervisor_read = True
    return request


async def test_only_a_marked_supervisor_read_passes_the_user_only_handlers(signin_config):
    actor = ActorReadIdentity(41, frozenset({11}))
    assert await require_user_or_legacy_operator(_marked(actor, supervisor_read=True)) is actor
    with pytest.raises(HTTPException, match="signin_required"):
        await require_user_or_legacy_operator(_marked(actor, supervisor_read=False))
    assert await deps.require_mail_session_or_operator(None, None, None, _marked(actor, supervisor_read=True)) is None
    with pytest.raises(HTTPException):
        await deps.require_mail_session_or_operator(None, None, None, _marked(actor, supervisor_read=False))


async def test_terminal_revisions_are_redacted_for_a_supervisor(monkeypatch):
    report = {"revisions": [{"id": 1, "context_sha256": "c" * 64}]}

    async def fixture_report(_db, _preset_id):
        return report

    monkeypatch.setattr(factory_maintenance, "terminal_revision_report", fixture_report)
    result = await factory_maintenance.terminal_revisions(11, Response(), ActorReadIdentity(41, frozenset({11})), None)
    assert result["revisions"] == [{"id": 1, "details_redacted": True}]
