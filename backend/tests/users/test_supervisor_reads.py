"""S3c: what a managed Supervisor may read, only on the teams it acts for."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request, Response, WebSocketException
from sqlalchemy import update
from starlette.requests import HTTPConnection

from app.api.v1 import deps, factory_maintenance
from app.api.v1.read_authority import (
    READ_AUTHORITY, SUPERVISOR_READS, ActorReadIdentity, require_agent_or_user, require_user_or_legacy_operator,
)
from app.models.database import (
    AgentTeamSlot, Campaign, GithubApprovalRequest, GithubHeadReview, GithubWorkItem, GithubWorkspace, SupervisorSession, TeamDirector,
)
from app.services import factory_projection_service as projections
from app.services import supervisor_caller as caller
from tests.signin_required import required_signin as required_signin
from tests.users.test_read_authority import SHORT_ROW, documented_rows
from tests.users.test_supervisor_caller import API, HEADERS
from tests.users.test_supervisor_caller import client as client
from tests.users.test_supervisor_caller import signin_config as signin_config
from tests.users.test_supervisor_caller import supervisor as supervisor
from tests.users.test_supervisor_caller import user_store as user_store
from tests.users.test_supervisor_writes_and_mail import teams as teams
from tests.users.test_user_sessions import issue_session
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]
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


async def test_approval_history_is_redacted_and_the_coordination_request_refused(client, teams, user_store):
    """A Supervisor cannot use the nonce, and the coordination request is not one of its reads. (#3250)"""
    async with user_store.begin() as db:
        db.add(GithubApprovalRequest(
            work_item_id=teams[0]["item_id"], request_kind="initial_plan", approval_round=1, status="pending",
            dispatch_nonce="synthetic-nonce", reason="synthetic-reason", request_fingerprint="fixture",
            owner_member_id=teams[0]["member_id"], leader_member_id=teams[0]["member_id"]))
    history, request = (API + "/agent-teams" + path for path in (
        "/github-work-items/{item_id}/approval-requests", "/github-scopes/{scope_id}/coordination-request"))
    response = await client.get(_on(history, teams[0]), headers=HEADERS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    (row,) = response.json()
    assert row["details_redacted"] is True and {"dispatch_nonce", "reason"}.isdisjoint(row)
    assert documented_rows(row) == [SHORT_ROW]
    assert refusal(await client.get(_on(request, teams[0]), headers=HEADERS)) == (401, "signin_required")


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
    assert await require_agent_or_user(_marked(actor, supervisor_read=True), None, None, None) is actor
    for unchecked in (actor, None):
        with pytest.raises(HTTPException, match="signin_required"):
            await require_agent_or_user(_marked(unchecked, supervisor_read=False), None, None, None)


async def test_terminal_revisions_are_redacted_for_a_supervisor(monkeypatch):
    report = {"revisions": [{"id": 1, "context_sha256": "c" * 64}]}

    async def fixture_report(_db, _preset_id):
        return report

    monkeypatch.setattr(factory_maintenance, "terminal_revision_report", fixture_report)
    result = await factory_maintenance.terminal_revisions(11, Response(), ActorReadIdentity(41, frozenset({11})), None)
    assert result["revisions"] == [{"id": 1, "details_redacted": True}]


WORKSPACES = API + "/agent-teams/presets/{preset_id}/supervisor-view/workspaces"
ACCEPTANCE = API + "/agent-teams/presets/{preset_id}/work-items/{item_id}/supervisor-view/acceptance"
SECRETS = ("fixture-lease-token", "/fixture/private/dispatch-1", "Fixture review summary", "https://evidence.invalid")


async def _seed_projections(user_store, teams):
    """Team 11: one leased and one disabled workspace; an old-attempt review newer than the current one."""
    from datetime import datetime, timedelta

    from sqlalchemy import select

    now = datetime.utcnow()
    async with user_store.begin() as db:
        slot = await db.scalar(select(AgentTeamSlot.id).where(AgentTeamSlot.preset_id == 11))
        item = await db.get(GithubWorkItem, 51)
        item.dispatch_nonce, item.owner_slot_id = "nonce-current", slot
        db.add_all([
            GithubWorkspace(scope_id=21, path="/fixture/private/dispatch-1", leased_item_id=51,
                            lease_token="fixture-lease-token", leased_owner_pid=4242, leased_owner_proc_start="99"),
            GithubWorkspace(scope_id=21, path="/fixture/private/dispatch-2", enabled=False, provision_error="boom"),
            GithubWorkspace(scope_id=21, path="/fixture/private/dispatch-3"),
            GithubWorkspace(scope_id=22, path="/fixture/other-team/dispatch-1"),  # team 12: never listed for 11
        ])
        for nonce, head, minutes in (("nonce-current", "a" * 40, 2), ("nonce-old", "b" * 40, 1)):
            db.add(GithubHeadReview(
                work_item_id=51, dispatch_nonce=nonce, pr_number=7, head_sha=head, reviewer_member_id=teams[0]["member_id"],
                verdict="accepted", summary="Fixture review summary", evidence_url="https://evidence.invalid/r",
                created_at=now - timedelta(minutes=minutes)))
    return slot


async def test_projections_return_only_their_whitelisted_keys(client, teams, user_store):
    from sqlalchemy import select

    from app.models.database import MailTeamMember

    slot = await _seed_projections(user_store, teams)
    async with user_store() as db:
        verifier_slot = await db.scalar(select(MailTeamMember.team_slot_id).where(
            MailTeamMember.id == teams[0]["member_id"]))
    workspaces = await client.get(_on(WORKSPACES, teams[0]), headers=HEADERS)
    acceptance = await client.get(_on(ACCEPTANCE, teams[0]), headers=HEADERS)
    for response in (workspaces, acceptance):
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert not any(secret in response.text for secret in SECRETS)
    rows = workspaces.json()
    assert {frozenset(row) for row in rows} == {frozenset({"workspace_id", "scope_id", "state", "item_id", "slot_id"})}
    assert [(row["state"], row["item_id"], row["slot_id"]) for row in rows] == [
        ("leased", 51, slot), ("disabled", None, None), ("available", None, None)]
    # The current attempt's verdict, not a newer one from an earlier attempt.
    assert acceptance.json() == {"item_id": 51, "head_sha": "a" * 40, "verdict": "accepted",
                                 "verifier_slot_id": verifier_slot, "recorded_at": acceptance.json()["recorded_at"]}
    assert acceptance.json()["recorded_at"] is not None


@pytest.mark.parametrize("path", [WORKSPACES, ACCEPTANCE])
async def test_projections_are_refused_after_the_supervisor_stops(client, teams, user_store, path):
    assert (await client.get(_on(path, teams[0]), headers=HEADERS)).status_code == 200
    async with user_store.begin() as db:
        await db.execute(update(SupervisorSession).where(SupervisorSession.id == 101).values(state="stopped"))
    assert refusal(await client.get(_on(path, teams[0]), headers=HEADERS)) == (403, "supervisor_pane_not_bound")


async def test_acceptance_refuses_another_teams_item_under_an_acting_team(client, teams, user_store):
    path = ACCEPTANCE.format(preset_id=11, item_id=52)
    assert refusal(await client.get(path, headers=HEADERS)) == (403, "supervisor_team_not_acting")
    director_id, _, director = await issue_session(user_store, "director-11", role="member")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=11, user_id=director_id))
    assert refusal(await client.get(path, headers=director)) == (403, "not_team_director")
    _, _, admin = await issue_session(user_store, "admin-11", role="admin")
    assert refusal(await client.get(path, headers=admin)) == (404, "work_item_not_found")


@pytest.mark.parametrize("path", [WORKSPACES, ACCEPTANCE])
async def test_projections_are_director_reads(client, teams, user_store, path):
    _, _, member = await issue_session(user_store, "member-11", role="member")
    assert refusal(await client.get(_on(path, teams[0]), headers=member)) == (403, "not_team_director")
    director_id, _, director = await issue_session(user_store, "director-11", role="member")
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=11, user_id=director_id))
    assert (await client.get(_on(path, teams[0]), headers=director)).status_code == 200
