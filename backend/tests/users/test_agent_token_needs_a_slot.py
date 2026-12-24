"""SI-A18 (#2641): with sign-in required, an agent's Mail token needs a current team, a slot, and a pane of that slot."""
import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.api.v1.deps import operator_write_context, require_current_mail_session
from app.config import settings
from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession
from app.models.schemas import MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from app.services.agent_team_service import agent_team_service
from tests import auth_clients as callers
from tests.test_auth_clients import SLOT_ID, TEAM_ID, session_maker  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

MAIL = f"{settings.api_v1_prefix}/agent-mail"
STALE = (401, "session_token_stale")
OTHER_TEAM, OTHER_SLOT = 8, 71


async def _registered_before_the_upgrade(db):
    await db.execute(update(MailAgentSession).values(team_preset_id=None, team_slot_id=None))


async def _slot_deleted(db):
    await agent_team_service.delete_slot(db, SLOT_ID)


async def _pane_of_another_slot(db):
    await db.execute(update(AgentPaneBinding).values(slot_id=OTHER_SLOT))


async def _pane_of_another_team(db):
    await db.execute(update(AgentPaneBinding).values(preset_id=OTHER_TEAM))


async def _slot_of_another_team(db):
    await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == SLOT_ID).values(preset_id=OTHER_TEAM))


async def _binding_of_another_process(db):
    await db.execute(update(AgentPaneBinding).values(pane_pid=1))


async def _binding_of_an_earlier_process_with_this_id(db):
    await db.execute(update(AgentPaneBinding).values(pane_proc_start="earlier"))


STATES = [_registered_before_the_upgrade, _slot_deleted, _pane_of_another_slot, _pane_of_another_team,
          _slot_of_another_team, _binding_of_another_process, _binding_of_an_earlier_process_with_this_id]


async def _add_another_slot(db):
    db.add(AgentTeamPreset(id=OTHER_TEAM, name="Other team", created_by="fixture", autonomy_enabled=False))
    db.add(AgentTeamSlot(id=OTHER_SLOT, preset_id=TEAM_ID, display_name="Other slot", provider="codex-cli",
                         repo_id="fixture", repo_path="/fixture", repo_name="fixture"))
    await db.commit()


async def _another_member(db):
    return await agent_mail_service.get_or_create_slot_member(db, await db.get_one(AgentTeamSlot, OTHER_SLOT))


def _answer(response):
    return response.status_code, response.json().get("detail")


async def _use_mail(agent, mate):
    """The inbox, a send, its thread and a decision. The decision names no real item: a usable token gets as far as 404."""
    sent = await agent.post(f"{MAIL}/messages", json={"recipient_member_id": mate.id, "body_markdown": "From the agent"})
    message = sent.json().get("id", 1)
    decision = {"work_item_id": 1, "dispatch_nonce": "none", "approval_request_id": 1, "decision": "approved", "reason": "-"}
    return [_answer(sent), _answer(await agent.get(f"{MAIL}/agent/inbox")),
            _answer(await agent.get(f"{MAIL}/messages/{message}/thread")),
            _answer(await agent.post(f"{MAIL}/decisions", json=decision))]


USABLE = [(200, None), (200, None), (200, None), (404, "work_item_not_found")]


@pytest.mark.parametrize("state", STATES)
async def test_a_token_without_a_current_slot_is_refused_and_can_still_close(state, session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db:
            await _add_another_slot(db)
            mate = await _another_member(db)
            async with callers.agent(app, db, slot_id=SLOT_ID) as agent:
                assert await _use_mail(agent, mate) == USABLE
                await state(db)
                await db.commit()
                assert await _use_mail(agent, mate) == [STALE] * 4
                assert _answer(await agent.post(f"{MAIL}/agent/close")) == (200, None)
                assert _answer(await agent.get(f"{MAIL}/agent/inbox")) == (401, "session_token_closed")


@pytest.mark.parametrize("state", STATES)
async def test_with_the_switch_off_the_same_token_still_works(state, session_maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "signin_required", False)
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db:
            await _add_another_slot(db)
            mate = await _another_member(db)
            async with callers.agent(app, db, slot_id=SLOT_ID) as agent:
                await state(db)
                await db.commit()
                assert await _use_mail(agent, mate) == USABLE


async def test_two_agents_at_once_keep_their_own_slots(session_maker):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db:
            await _add_another_slot(db)
            mate = await _another_member(db)
            async with callers.agent(app, db, slot_id=SLOT_ID) as first, callers.agent(app, db, slot_id=OTHER_SLOT) as second:
                await agent_mail_service.send_message(
                    db, MailMessageCreate(recipient_member_id=mate.id, body_markdown="For the second"), auto_nudge=False)
                inboxes = [(await agent.get(f"{MAIL}/agent/inbox")).json()["messages"] for agent in (first, second)]
    assert [[message["body_markdown"] for message in inbox] for inbox in inboxes] == [[], ["For the second"]]


@pytest.mark.parametrize("tokens_required", [True, False])
@pytest.mark.parametrize("missing", ["team_preset_id", "team_slot_id"])
async def test_a_later_check_in_a_request_refuses_a_session_that_lost_its_team_or_slot(
    missing, tokens_required, session_maker, monkeypatch,  # noqa: F811
):
    """These checks have no database, so they do not see the binding. The rule must hold without it."""
    monkeypatch.setattr(settings, "mail_capability_tokens_required", tokens_required)
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID):
            session = await db.scalar(select(MailAgentSession))
            require_current_mail_session(session)
            setattr(session, missing, None)
            with pytest.raises(HTTPException) as refused:
                require_current_mail_session(session)
            assert (refused.value.status_code, refused.value.detail) == STALE
            if missing == "team_slot_id":
                monkeypatch.setattr(settings, "signin_required", False)
                require_current_mail_session(session)
            await db.rollback()


@pytest.mark.parametrize("missing", ["team_preset_id", "team_slot_id"])
async def test_an_audit_event_does_not_name_an_agent_without_a_slot(missing, session_maker, monkeypatch):  # noqa: F811
    with callers.gated_app(session_maker) as app:
        async with session_maker() as db, callers.agent(app, db, slot_id=SLOT_ID) as agent:
            async def context():
                found = await operator_write_context(
                    origin=None, x_synth_city_session_token=agent.headers["X-Synth-City-Session-Token"], db=db)
                return found["via"], found["session_id"] is not None, found["session_problem"]

            assert await context() == ("mail_tool", True, None)
            await db.execute(update(MailAgentSession).values({missing: None}))
            await db.commit()
            assert await context() == ("api", False, "stale")
            monkeypatch.setattr(settings, "signin_required", False)
            assert await context() == ("mail_tool", True, None)
