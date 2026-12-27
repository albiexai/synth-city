"""Delegation keeps the mounted write and Agent Mail policies in force."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import Response, routing
from sqlalchemy import literal, select, update

from app.api.v1 import agent_teams, deps, factory_maintenance, mobile_session_authority
from app.api.v1.route_authority import ROUTE_AUTHORITY
from app.config import settings
from app.main import app
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, CampaignPaceRequest, CampaignSnapshot, FactoryAuditEvent,
    FactoryUser, GithubWorkItem, MailAgentSession, MailExternalActor, MailMessage, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services import factory_audit_service as audit
from app.services import github_accepted_delivery_service as delivery
from app.services import github_issue_difficulty_service as difficulty
from app.services import supervisor_caller as caller, supervisor_ownership
from app.services.agent_mail_service import agent_mail_service
from app.services.external_agent_mail_service import external_agent_mail_service
from app.services.github_client import GithubMergeUnconfirmed
from app.services.principal import current_principal
from app.services.supervisor_caller import SUPERVISOR_WRITES
from tests import auth_clients
from tests.agent_teams.test_campaign_pace_summary import _payload, _submission
from tests.agent_teams.test_end_stopped_work_item import _body
from tests.agent_teams.test_scope_amendments import green_runs
from tests.factory.test_factory_context_keys import add_team
from tests.signin_required import required_signin as required_signin
from tests.users.test_mobile_sessions import mobile_config as mobile_config
from tests.users.test_supervisor_caller import API, HEADERS, MAIL, client, signin_config, supervisor, user_store
from tests.users.test_user_sessions import issue_session
from tests.users.test_users_api import refusal

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]
TEAMS = API + "/agent-teams"
HEAD = "a" * 40
CLOCK = datetime.now(timezone.utc).replace(tzinfo=None)
PAUSE = {"paused": True, "reason": "Fixture pause."}
MAIL_SESSION_HEADER = "X-Synth-City-Session-Token"
WRITES = (
    ("POST", "/presets/{preset_id}/work-items/{item_id}/end-stopped", _body(51, "deferred")),
    ("PUT", "/github-scopes/{scope_id}/work-items/{work_item_id}/disposition",
     {"kind": "waiting", "dependency_issue_number": 2, "reason": "Await a fixture dependency."}),
    ("POST", "/github-work-items/{work_item_id}/retry", None),
    ("PUT", "/presets/{preset_id}/dispatch-pause", PAUSE),
    ("POST", "/campaigns/{campaign_id}/snapshot/recompute", None),
    ("DELETE", "/github-scopes/{scope_id}/work-items/{work_item_id}/disposition", {"reason": "Fixture."}),
    ("POST", "/presets/{preset_id}/work-items/{item_id}/recovery-merge",
     {"expected_head_sha": HEAD, "reason": "Recover the fixture's accepted head."}),
)


@pytest_asyncio.fixture
async def teams(supervisor, user_store, monkeypatch):
    await add_team(user_store, 12, "Bound but undirected", scope=(22, "fixture", "bound"))
    await add_team(user_store, 13, "Directed but unbound", scope=(23, "fixture", "unbound"))
    monkeypatch.setattr(agent_mail_service, "wake_members_with_results", AsyncMock(return_value={}))
    monkeypatch.setattr(external_agent_mail_service, "check_send_rate_limit", lambda _id: None)

    targets = []
    async with user_store.begin() as db:
        db.add(TeamDirector(preset_id=13, user_id=31))
        for index, repo in enumerate(("repo", "bound", "unbound")):
            preset_id, scope_id, item_id, campaign_id = (11 + index, 21 + index, 51 + index, 61 + index)
            preset = await db.get(AgentTeamPreset, preset_id)
            preset.supervisor_actor_id = 41 if index < 2 else None
            preset.autonomy_enabled = True
            (await db.get(TeamGithubScope, scope_id)).enabled = True
            slot = AgentTeamSlot(preset_id=preset_id, position=0, display_name=repo, provider="codex-cli",
                                 repo_id=repo, repo_name=repo, repo_path=f"/fixture/{repo}")
            campaign = Campaign(id=campaign_id, preset_id=preset_id, started_at=CLOCK - timedelta(days=1),
                                selector="label:fixture", team_context_key=await audit.context_key_for(db, "team", preset_id))
            db.add_all([
                slot, campaign,
                GithubWorkItem(id=item_id, scope_id=scope_id, issue_number=1, issue_title="Fixture",
                               issue_url=f"https://github.com/fixture/{repo}/issues/1", github_updated_at=CLOCK),
            ])
            await db.flush()
            member = await agent_mail_service.get_or_create_slot_member(db, slot)
            targets.append(dict(preset_id=preset_id, scope_id=scope_id, item_id=item_id, work_item_id=item_id,
                                campaign_id=campaign_id, member_id=member.id))
    return targets


async def test_exact_write_allowlist():
    assert SUPERVISOR_WRITES == {(method, TEAMS + path) for method, path, _ in WRITES}
    assert SUPERVISOR_WRITES <= ROUTE_AUTHORITY.keys()


@pytest.mark.parametrize(("method", "path", "body"), WRITES, ids=lambda value: value if isinstance(value, str) else None)
async def test_writes_require_acting_team_and_admin_owner(client, teams, user_store, monkeypatch, method, path, body):
    async def inert_endpoint(*, dependant, values, is_coroutine):
        principal = current_principal.get()
        assert (principal.user_id, principal.credential, principal.supervisor_actor_id) == (31, "supervisor_pane", 41)
        return Response(status_code=204)

    monkeypatch.setattr(routing, "run_endpoint_function", inert_endpoint)
    for target, code in zip(teams, (None, "supervisor_team_not_acting", "supervisor_team_not_acting"), strict=True):
        response = await client.request(method, TEAMS + path.format_map(target), headers=HEADERS, json=body)
        if code is None:
            assert response.status_code == 204, response.text
        else:
            assert refusal(response) == (403, code)

    async with user_store.begin() as db:
        (await db.get(FactoryUser, 31)).role = "member"
    response = await client.request(method, TEAMS + path.format_map(teams[0]), headers=HEADERS, json=body)
    assert refusal(response) == (403, "admin_required")


@pytest.mark.parametrize(("method", "path"), [
    ("PATCH", TEAMS + "/presets/11"),
    ("POST", TEAMS + "/presets/11/work-items/51/resume-observation"),
    ("GET", API + "/users"),
    ("POST", MAIL + "/actors/41/revoke"),
    ("POST", MAIL + "/broadcasts"),
])
async def test_unlisted_routes_refuse_a_directing_admins_supervisor(client, method, path):
    assert refusal(await client.request(method, path, headers=HEADERS)) == (403, "supervisor_route_not_allowed")


async def test_dispatch_pause_is_audited_as_the_delegated_user(client, user_store):
    response = await client.put(TEAMS + "/presets/11/dispatch-pause", headers=HEADERS,
                                json={"paused": True, "reason": "Pause fixture dispatch."})
    assert response.status_code == 200, response.text
    async with user_store() as db:
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.actor_credential == "supervisor_pane"))
        assert event.actor_user_id == 31 and event.context_snapshot["external_actor_id"] == 41


async def recovery_merge_after_authority_change(client, user_store, monkeypatch, merge_policy, change):
    async with user_store.begin() as db:
        item = await db.get(GithubWorkItem, 51)
        item.dispatch_status = "escalated"
        item.dispatch_nonce = "fixture-attempt"
        item.dispatch_head_ref = "fixture-head"
        item.dispatch_base_ref = "origin/fixture-base"
        item.active_scope_revision = 1
        item.pr_number = 22
        item.delivery_policy = {"required_checks": [{"name": "required", "app_slug": "github-actions"}]}
        (await db.get(TeamGithubScope, 21)).merge_policy = merge_policy

    changes = {
        "stopped": (SupervisorSession, 101, {"state": "stopped", "ended_at": CLOCK}),
        "demoted": (FactoryUser, 31, {"role": "member"}),
        "unbound": (AgentTeamPreset, 11, {"supervisor_actor_id": None}),
    }

    async def observe_checks(*_args):
        model, key, values = changes[change]
        async with user_store.begin() as db:
            row = await db.get(model, key)
            for name, value in values.items():
                setattr(row, name, value)
        return green_runs(HEAD, ["required"])

    checks = AsyncMock(side_effect=observe_checks)
    github = SimpleNamespace(
        get_combined_status_for_ref=AsyncMock(return_value={"state": "success", "statuses": []}),
        merge_pull=AsyncMock(side_effect=GithubMergeUnconfirmed(False)),
    )
    monkeypatch.setattr(agent_teams, "github_client", github)
    monkeypatch.setattr(delivery.verification, "_approval_gate_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(delivery.verification, "_auto_merge_budget_exhausted", AsyncMock(return_value=False))
    monkeypatch.setattr(delivery, "_check_acceptance", AsyncMock(return_value=1))
    monkeypatch.setattr(delivery.verification, "normalize_base_ref", AsyncMock(return_value="fixture-base"))
    monkeypatch.setattr(delivery, "_read_candidate", AsyncMock(return_value={"base": {"sha": "b" * 40}}))
    monkeypatch.setattr(delivery, "observe_tracked_checks", checks)
    response = await client.post(TEAMS + "/presets/11/work-items/51/recovery-merge", headers=HEADERS,
                                 json=WRITES[-1][2])
    return response, checks, github.merge_pull


@pytest.mark.parametrize(("policy", "change", "expected"), [
    ("human", None, (409, "recovery_merge_human_policy_supervisor")),
    ("auto", "stopped", (403, "supervisor_pane_not_bound")),
    ("auto", "demoted", (403, "admin_required")),
    ("auto", "unbound", (403, "supervisor_team_not_acting")),
])
async def test_recovery_merge_rechecks_authority_before_mutation(
    client, teams, user_store, monkeypatch, policy, change, expected,
):
    response, checks, merge = await recovery_merge_after_authority_change(
        client, user_store, monkeypatch, policy, change,
    )
    assert refusal(response) == expected
    if change is None:
        checks.assert_not_awaited()
    else:
        checks.assert_awaited_once()
    merge.assert_not_awaited()


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Recheck the acting team and owner role before merging.")
@pytest.mark.parametrize("change", ["demoted", "unbound"])
async def test_final_recovery_authority_guard_removal(client, teams, user_store, monkeypatch, change):
    async def ignore_team_change(request, db, *, fresh):
        actual = await caller.resolve_supervisor_caller(request, db, fresh=fresh)
        return replace(actual, teams=frozenset({11}))

    if change == "demoted":
        monkeypatch.setattr(supervisor_ownership, "is_active_admin", AsyncMock(return_value=True))
    else:
        monkeypatch.setattr(factory_maintenance, "resolve_supervisor_caller", ignore_team_change)

    response, checks, merge = await recovery_merge_after_authority_change(
        client, user_store, monkeypatch, "auto", change,
    )
    if checks.await_count != 1 or merge.await_count != 1:
        pytest.fail("The isolated merge boundary did not run.")
    assert response.status_code == 403


async def test_mail_sends_and_thread_actions_follow_current_acting_scope(client, teams, user_store):
    body = {"subject": "Fixture request", "body_markdown": "Review this fixture."}
    for path in ("/messages", "/context-requests", "/handoffs"):
        for target in teams:
            response = await client.post(MAIL + path, headers=HEADERS,
                                         json={**body, "recipient_member_id": target["member_id"]})
            assert response.status_code == (200 if target is teams[0] else 403), response.text
            if target is teams[0] and path == "/context-requests":
                root = response.json()["message"]["id"]

    async with user_store.begin() as db:
        row = await db.get(MailMessage, root)
        row.request_status = "answered"
        other = MailMessage(kind="context_request", sender_actor_id=41, sender_type="external_actor",
                            recipient_member_id=teams[1]["member_id"], request_status="answered", body_markdown="Fixture.")
        db.add(other)
        await db.flush()
        outside = other.id

    for subject, message_id in (("acting", root), ("outside", outside)):
        for path in (f"/threads/{message_id}", f"/requests/{message_id}/status", f"/requests/{message_id}/wait"):
            response = await client.get(MAIL + path, headers=HEADERS)
            assert response.status_code == (200 if subject == "acting" else 404), response.text
        response = await client.post(MAIL + f"/threads/{message_id}/replies", json=body, headers=HEADERS)
        assert response.status_code == (200 if subject == "acting" else 404), response.text
        response = await client.post(MAIL + f"/requests/{message_id}/ack", headers=HEADERS)
        assert response.status_code == (200 if subject == "acting" else 400), response.text
        response = await client.post(MAIL + f"/requests/{message_id}/actor-ack", headers=HEADERS)
        assert response.status_code == (200 if subject == "acting" else 403), response.text


async def test_mail_checkin_and_difficulty_follow_acting_teams(client, teams, monkeypatch):
    monkeypatch.setattr(difficulty, "_repository_token", AsyncMock(return_value=None))
    read = AsyncMock(return_value={"difficulty:medium"})
    monkeypatch.setattr(difficulty, "_read_labels", read)
    for target in teams:
        status = 200 if target is teams[0] else 403
        response = await client.post(MAIL + "/supervisor-checkin", headers=HEADERS, json={
            "preset_id": target["preset_id"], "next_check_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        })
        assert response.status_code == status, response.text
        response = await client.put(MAIL + f"/work-items/{target['item_id']}/difficulty",
                                    headers=HEADERS, json={"difficulty": "medium"})
        assert response.status_code == status, response.text
    read.assert_awaited_once()


async def test_campaign_pace_only_accepts_a_currently_acting_author(client, teams, user_store):
    async with user_store.begin() as db:
        for index, target in enumerate(teams):
            campaign = await db.get(Campaign, target["campaign_id"])
            campaign.status, campaign.finished_at = "finished", CLOCK
            snapshot = CampaignSnapshot(campaign_id=campaign.id, version=1, payload=_payload(campaign),
                                        calculation_version="fixture", created_by="operator")
            message = MailMessage(kind="context_request", body_markdown="Fixture pace request.", request_status="pending")
            db.add_all([snapshot, message])
            await db.flush()
            db.add(CampaignPaceRequest(campaign_id=campaign.id, snapshot_id=snapshot.id, snapshot_version=1,
                                       status="open", mail_root_id=message.id, author_role="supervisor",
                                       author_actor_id=41, author_label="Supervisor", sent_at=CLOCK))
            target["pace_request"] = message.id

    for target in teams:
        response = await client.post(MAIL + f"/campaign-summaries/{target['pace_request']}", headers=HEADERS,
                                     json=_submission().model_dump())
        assert response.status_code == (200 if target is teams[0] else 403), response.text


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="An unlisted write cannot accept a pane credential.")
async def test_write_allowlist_removal(client, monkeypatch):
    async def inert_endpoint(**_kwargs):
        return Response(status_code=204)

    monkeypatch.setattr(routing, "run_endpoint_function", inert_endpoint)
    monkeypatch.setattr(caller, "SUPERVISOR_WRITES", SUPERVISOR_WRITES | {("PATCH", TEAMS + "/presets/{preset_id}")})
    response = await client.patch(TEAMS + "/presets/11", headers=HEADERS, json={"name": "Fixture"})
    if response.status_code != 204:
        pytest.fail("The inert handler did not run.")
    assert response.status_code == 403


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="A directed team must also be in the actor's acting scope.")
async def test_acting_team_guard_removal(client, teams, monkeypatch):
    async def inert_endpoint(**_kwargs):
        return Response(status_code=204)

    async def omit_acting_scope_check(request, db):
        binding = await caller.resolve_supervisor_caller(request, db)
        return replace(binding, teams=frozenset({13}))

    monkeypatch.setattr(routing, "run_endpoint_function", inert_endpoint)
    monkeypatch.setattr(deps, "resolve_supervisor_caller", omit_acting_scope_check)
    response = await client.put(TEAMS + "/presets/13/dispatch-pause", headers=HEADERS,
                                json={"paused": True, "reason": "Fixture pause."})
    if response.status_code != 204:
        pytest.fail("The inert handler did not run.")
    assert response.status_code == 403


async def test_supervisor_inbox_and_shim_reads_are_scoped(client, teams, user_store):
    visible = []
    async with user_store.begin() as db:
        for target in teams:
            message = MailMessage(
                kind="message", sender_type="member", sender_member_id=target["member_id"],
                body_markdown="Fixture report.", audience_type="team_preset", audience_id=str(target["preset_id"]),
                payload={"supervisor_actor_id": 41},
            )
            db.add(message)
            await db.flush()
            if target is teams[0]:
                visible.append(message.id)

    response = await client.get(MAIL + "/supervisor-inbox", headers=HEADERS)
    assert response.status_code == 200 and [message["id"] for message in response.json()] == visible
    for target in teams:
        response = await client.get(TEAMS + f"/presets/{target['preset_id']}/github-work-items", headers=HEADERS)
        assert response.status_code == (200 if target is teams[0] else 403), response.text


@pytest.mark.parametrize("key", ["", auth_clients.EMERGENCY_KEY], ids=["no-key", "key"])
@pytest.mark.parametrize("credential", ["pane", "token"])
async def test_a_supervisor_reads_mail_only_through_its_own_teams(client, teams, user_store, monkeypatch, credential, key):
    monkeypatch.setattr(settings, "operator_token", key)
    token = "synthetic-supervisor-token"
    async with user_store.begin() as db:
        (await db.get(MailExternalActor, 41)).token_hash = external_agent_mail_service._hash_token(token)
        roots = [MailMessage(kind="context_request", sender_actor_id=41, sender_type="external_actor",
                             recipient_member_id=team["member_id"], request_status="pending",
                             body_markdown=f"Fixture text {team['preset_id']}.") for team in teams]
        db.add_all(roots)
        await db.flush()
        threads = [root.id for root in roots]
        slot_id = await db.scalar(select(AgentTeamSlot.id).where(AgentTeamSlot.preset_id == 11))
    headers = HEADERS if credential == "pane" else {"Authorization": f"Bearer {token}"}

    # The factory's own Mail pages are for people and agents. The answer does not depend on a configured key.
    for path in ("/team?sync=false", *(f"/messages/{thread}/thread" for thread in threads)):
        response = await client.get(f"{API}/agent-mail{path}", headers=headers)
        assert refusal(response) == (401, "operator_token_required"), path
        assert "Fixture text" not in response.text

    # Its own route opens the thread of the team it acts for, and no other.
    answers = [await client.get(f"{MAIL}/threads/{thread}", headers=headers) for thread in threads]
    assert [answer.status_code for answer in answers] == [200, 404, 404]
    assert answers[0].json()["root"]["body_markdown"] == "Fixture text 11."

    # A signed-in person reads every thread, and a team's agent reads its own.
    _, _, person = await issue_session(user_store, "mail-reader")
    for thread in threads:
        assert (await client.get(f"{API}/agent-mail/messages/{thread}/thread", headers=person)).status_code == 200
    async with user_store() as db, auth_clients.agent(app, db, slot_id=slot_id) as agent:
        answers = [await agent.get(f"{API}/agent-mail/messages/{thread}/thread") for thread in threads]
    assert [answer.status_code for answer in answers] == [200, 403, 403]

    # The install pages stay with the admin, also without a key.
    _, _, admin = await issue_session(user_store, "install-reader", role="admin")
    snippets = f"{API}/agent-mail/install/snippets"
    assert (await client.get(snippets, headers=admin)).status_code == 200
    assert refusal(await client.get(snippets, headers=person)) == (403, "admin_required")


async def dispatch_pause(client, headers):
    return await client.put(TEAMS + "/presets/11/dispatch-pause", headers=headers, json=PAUSE)


async def revoke_fixture_actor(user_store):
    async with user_store.begin() as db:
        (await db.get(MailExternalActor, 41)).revoked_at = CLOCK


async def test_revoked_actor_cannot_use_a_supervisor_write(client, user_store):
    await revoke_fixture_actor(user_store)
    assert refusal(await dispatch_pause(client, HEADERS)) == (403, "supervisor_pane_not_bound")
    async with user_store() as db:
        assert not (await db.get(AgentTeamPreset, 11)).dispatch_paused


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="A revoked actor must be refused on the write path.")
async def test_actor_revocation_guard_removal(client, user_store, monkeypatch):
    await revoke_fixture_actor(user_store)
    columns = {name: getattr(MailExternalActor, name) for name in ("id", "owner_user_id")}
    monkeypatch.setattr(caller, "MailExternalActor", SimpleNamespace(
        __clause_element__=lambda: MailExternalActor.__table__, revoked_at=literal(None), **columns,
    ))

    async def inert_endpoint(**_kwargs):
        return Response(status_code=204)

    monkeypatch.setattr(routing, "run_endpoint_function", inert_endpoint)
    response = await dispatch_pause(client, HEADERS)
    if response.status_code != 204:
        pytest.fail("The inert write handler did not run.")
    assert response.status_code == 403


@pytest.mark.parametrize("write", [WRITES[1], WRITES[2]], ids=["disposition", "retry"])
async def test_mixed_mail_session_refused_before_mail_authority(client, teams, supervisor, write):
    method, path, body = write
    response = await client.request(method, TEAMS + path.format_map(teams[0]), json=body,
                                    headers={**HEADERS, MAIL_SESSION_HEADER: "fixture"})
    assert refusal(response) == (400, "supervisor_mixed_credentials")
    assert supervisor.calls == 0


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Mail session selection must respect the pane header.")
@pytest.mark.parametrize("write", [WRITES[1], WRITES[2]], ids=["disposition", "retry"])
async def test_mixed_mail_session_guard_removal(client, teams, monkeypatch, write):
    monkeypatch.setattr(deps, "SESSION_HEADER", "X-Inert-Fixture-Header")
    method, path, body = write
    response = await client.request(method, TEAMS + path.format_map(teams[0]), json=body,
                                    headers={**HEADERS, MAIL_SESSION_HEADER: "fixture"})
    if refusal(response) != (401, "session_token_invalid"):
        pytest.fail("The isolated Mail session path did not run.")
    assert response.status_code == 400


async def issue_mobile_headers(user_store):
    _, _, headers = await issue_session(user_store, "fixture-mobile-admin", role="admin", client="mobile")
    return headers


@pytest.mark.usefixtures("mobile_config")
async def test_mobile_only_and_mixed_supervisor_credentials(client, user_store, supervisor):
    mobile_headers = await issue_mobile_headers(user_store)
    assert refusal(await dispatch_pause(client, mobile_headers)) == (403, "read_only_session")
    assert refusal(await dispatch_pause(client, {**HEADERS, **mobile_headers})) == (400, "supervisor_mixed_credentials")
    assert refusal(await dispatch_pause(client, {**HEADERS, **mobile_headers, "Origin": "http://127.0.0.1:8000"})) == (
        403, "supervisor_request_not_direct",
    )
    assert supervisor.calls == 0
    async with user_store() as db:
        assert not (await db.get(AgentTeamPreset, 11)).dispatch_paused


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Mixed credentials must reach the Supervisor guard.")
@pytest.mark.usefixtures("mobile_config")
async def test_mobile_mixed_credential_guard_removal(client, user_store, monkeypatch):
    mobile_headers = await issue_mobile_headers(user_store)
    monkeypatch.setattr(mobile_session_authority, "SESSION_HEADER", "X-Inert-Fixture-Header")
    response = await dispatch_pause(client, {**HEADERS, **mobile_headers})
    if refusal(response) != (403, "read_only_session"):
        pytest.fail("The isolated mobile write restriction did not run.")
    assert response.status_code == 400


DISPOSITION = TEAMS + "/github-scopes/21/work-items/51/disposition"


@pytest.mark.parametrize(("sender", "expected"), [
    ("supervisor", (200, True)), ("director", (200, True)), ("leader", (200, True)),
    ("member", (403, "not_team_director")), ("other_director", (403, "not_team_director")),
    ("other_supervisor", (403, "supervisor_team_not_acting")), ("builder", (403, "current_leader_required")),
    ("other_leader", (403, "current_leader_required")),
])
async def test_clear_authority(teams, user_store, sender, expected):
    mark = {"kind": "waiting", "audit_event_id": 7, "dependency_issue_number": 2, "reason": "Fixture"}
    async with user_store() as db:
        slots = {slot.preset_id: slot for slot in await db.scalars(select(AgentTeamSlot))}
        builder = AgentTeamSlot(preset_id=11, position=1, display_name="Builder", provider="codex-cli",
                                repo_id="repo", repo_name="repo", repo_path="/fixture/repo")
        db.add(builder)
        for preset_id in (11, 12):
            (await db.get(AgentTeamPreset, preset_id)).leader_slot_id = slots[preset_id].id
        (await db.get(GithubWorkItem, 51)).attention_disposition = mark
        if sender == "other_supervisor":
            (await db.get(AgentTeamPreset, 11)).supervisor_actor_id = None
        await db.commit()
        async with auth_clients.agent(app, db, slot_id=slots[11].id) as leader, {
            "director": lambda: auth_clients.director(app, db, 11), "member": lambda: auth_clients.member(app, db),
            "other_director": lambda: auth_clients.director(app, db, 12),
            "other_leader": lambda: auth_clients.agent(app, db, slot_id=slots[12].id),
            "builder": lambda: auth_clients.agent(app, db, slot_id=builder.id),
        }.get(sender, lambda: auth_clients.anonymous(app))() as other:
            await db.execute(update(MailAgentSession).values(
                mailbox_status="connected", wake_enabled=True, last_seen_at=CLOCK))
            await db.commit()
            response = await (leader if sender == "leader" else other).request(
                "DELETE", "http://127.0.0.1:8000" + DISPOSITION, json={"reason": "Fixture."},
                headers=HEADERS if "supervisor" in sender else {})
        cleared = expected == (200, True)
        assert ((200, response.json().get("cleared")) if cleared else refusal(response)) == expected, response.text
        assert (await db.get(GithubWorkItem, 51, populate_existing=True)).attention_disposition == (
            None if cleared else mark)


async def _new_mark(client):
    return await client.put(DISPOSITION, headers=HEADERS, json={
        "kind": "waiting", "dependency_issue_number": 2, "reason": "Fixture."})


async def test_new_mark_on_unstarted_item_explains_the_link(client, teams):
    response = await _new_mark(client)
    assert response.status_code == 409 and response.json()["detail"] == {
        "code": "use_blocked_by_link",
        "message": "This item has not started. Open issue #1 on GitHub and add 'blocked by #2'. "
                   "The factory holds it until #2 is delivered."}
