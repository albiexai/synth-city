"""A chat reaches a Supervisor only with its owner's authority, and what a removal ends (v4.7, #2742)."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, text, update

from app.models.database import (
    AgentTeamPreset, ConversationConfirmation, ConversationLink, ConversationLinkCode, ConversationMessage,
    ConversationPart, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services import agent_team_supervisor_service as binding
from app.services import factory_audit_service as audit
from app.services import team_directors_service as users
from app.services.agent_team_service import agent_team_service
from app.services.conversation import links, states, store
from app.services.conversation.authority import DeliveryTarget, cancel_for, resolve_link
from app.services.github_client import GithubUserProfile
from app.services.principal import Principal
from app.services.supervisor_sessions import reconcile, service
from tests.conversation.conftest import ACTOR, NOW, link

pytestmark = pytest.mark.asyncio

OTHER_ACTOR, OTHER_LINK = 8, 3  # of user 2
KEY = Principal(2, "admin", "emergency_key", "api")
BY = audit.derive_actor(actor_kind="system")
LOST = "Synth City: Your Supervisor lost a team, so your waiting message was cancelled."
LATER = NOW + timedelta(minutes=1)
BEFORE = {
    "messages": ["waiting", "delivering", "queued"], "mark": None, "parts": ["sent", "sending", "waiting"],
    "confirmations": ["sending", "open", "reserved", "confirmed", "claimed"], "reasons": set(), "notices": []}


def ended(reason: str, *, replies: bool) -> dict:
    after = {**BEFORE, "messages": ["failed", "delivering", "queued"], "mark": reason, "reasons": {reason},
             "confirmations": ["cancelled"] * 4 + ["claimed"]}
    if replies:
        return {**after, "messages": ["failed", "delivering", "failed"], "parts": ["sent", "failed", "failed"]}
    return {**after, "notices": [LOST]}


@pytest_asyncio.fixture
async def factory(sessions):
    """User 1 has teams 1 and 2, one Supervisor and two chats. User 2 has team 3, and also directs the first two."""
    links._attempts.clear()
    async with sessions.begin() as db:
        await db.execute(update(FactoryUser).values(github_user_id=100, github_login="first"))
        await db.execute(update(MailExternalActor).values(owner_user_id=1))
        db.add(FactoryUser(id=2, display_name="Second", role="admin"))
        await db.flush()
        db.add(MailExternalActor(id=OTHER_ACTOR, actor_key="other", display_name="Other", token_hash="y",
                                 owner_user_id=2))
        await db.flush()
        db.add_all([AgentTeamPreset(id=team, name=f"Team {team}", supervisor_actor_id=actor,
                                    supervisor_binding_source="team")
                    for team, actor in ((1, ACTOR), (2, ACTOR), (3, OTHER_ACTOR))])
        db.add(link(OTHER_LINK, actor_id=OTHER_ACTOR, owner_user_id=2))
        await db.flush()
        db.add_all([TeamDirector(preset_id=team, user_id=user) for team, user in (
            (1, 1), (1, 2), (2, 1), (2, 2), (3, 2))])
        db.add(TeamGithubScope(id=1, preset_id=2, repo_owner="o", repo_name="r", repo_path="/r"))
        for chat in (1, 2, OTHER_LINK):
            await fill(db, chat)
        if db.get_bind().dialect.name == "postgresql":  # its counter does not know the fixed ids
            await db.execute(text("SELECT setval(pg_get_serial_sequence('conversation_links', 'id'), 10)"))
    yield sessions
    links._attempts.clear()


async def fill(db, chat: int) -> None:
    """One message in each state that a removal can meet."""
    of = await db.get_one(ConversationLink, chat)
    owner = {"direction": "in", "speaker": "owner", "kind": "text", "now": NOW}
    reply = {"direction": "out", "speaker": "supervisor", "now": NOW}
    for state in ("waiting", "delivering"):
        await store.add_message(db, of, state=state, body="secret words", **owner)
    answer = await store.add_message(db, of, kind="progress", state="queued", body="abc", **reply)
    db.add_all([ConversationPart(message_id=answer.id, part_no=number, start=number - 1, end=number, state=state,
                                 created_at=NOW) for number, state in enumerate(BEFORE["parts"], 1)])
    for state in BEFORE["confirmations"]:
        asked = await store.add_message(db, of, kind="confirmation_request", state="sent", **reply)
        db.add(ConversationConfirmation(message_id=asked.id, state=state, action="a", target="t", created_at=NOW))


async def chat(sessions, number: int) -> dict:
    """What another session sees of this chat."""
    message, confirmation, part = ConversationMessage, ConversationConfirmation, ConversationPart
    async with sessions() as db:
        rows = (await db.scalars(select(message).where(message.link_id == number).order_by(message.id))).all()
        asked = (await db.scalars(select(confirmation).join(message, message.id == confirmation.message_id).where(
            message.link_id == number).order_by(confirmation.id))).all()
        [answer] = [row for row in rows if row.kind == "progress"]
        parts = (await db.scalars(select(part).where(part.message_id == answer.id).order_by(part.id))).all()
    own = [row for row in rows if row.kind in ("text", "progress")]
    reasons = {row.state_reason for row in own} | {row.cancel_reason for row in asked} | {
        row.failure_code for row in parts}
    return {"messages": [row.state for row in own], "mark": own[1].cancel_requested_at and own[1].cancel_reason,
            "parts": [row.state for row in parts], "confirmations": [row.state for row in asked],
            "reasons": reasons - {None}, "notices": [row.body for row in rows if row.kind == "notice"]}


async def act(sessions, function, *args, **kwargs):
    async with sessions.begin() as db:
        return await function(db, *args, **kwargs)


async def resolved(sessions, number=1, now=NOW):
    async with sessions() as db:
        return await resolve_link(db, number, now=now)


async def bind(db, team, actor):
    await users.serialize_policy_write(db)
    await binding.apply_binding(db, team, actor_id=actor, grace_seconds=None, set_grace=False, recording_actor=BY,
                                now=NOW)


async def unlink(db, number, now=NOW):
    await links.remove_link(db, number, reason="owner", now=now, recording_actor=BY)


async def add_codes(sessions):
    """Unused codes of both users, for each channel. Returns the text of each one."""
    codes = {}
    for user, actor in ((1, ACTOR), (2, OTHER_ACTOR)):
        for channel in ("slack", "whatsapp"):
            codes[user, channel], _ = await act(
                sessions, links.create_code, user_id=user, channel=channel, actor_id=actor, now=NOW)
    return codes


async def live_codes(sessions):
    async with sessions() as db:
        return {(row.user_id, row.channel) for row in await db.scalars(select(ConversationLinkCode).where(
            ConversationLinkCode.cancelled_at.is_(None)))}


async def test_removing_a_link_ends_all_four_kinds(factory):
    codes = await add_codes(factory)
    await act(factory, unlink, 1)
    assert await chat(factory, 1) == ended("link_removed", replies=True)
    assert await live_codes(factory) == set(codes) - {(1, "slack")}
    assert await chat(factory, 2) == await chat(factory, OTHER_LINK) == BEFORE


async def test_losing_one_team_keeps_the_link_and_replies(factory):
    await act(factory, users.remove_director, KEY, 1, 1)
    assert await chat(factory, 1) == await chat(factory, 2) == ended("team_lost", replies=False)
    assert await chat(factory, OTHER_LINK) == BEFORE
    assert await resolved(factory) == DeliveryTarget(1, ACTOR, None, "ended")


async def test_losing_the_last_team_stops_delivery(factory):
    for team in (1, 2):
        assert isinstance(await resolved(factory), DeliveryTarget)
        await act(factory, users.remove_director, KEY, team, 1)
    assert await resolved(factory) == "no_team"
    async with factory() as db:
        assert (await db.get_one(ConversationLink, 1)).removed_at is None


@pytest.mark.parametrize("change, refusal", [
    (update(ConversationLink).where(ConversationLink.id == 1).values(removed_at=NOW), "link_removed"),
    (update(FactoryUser).where(FactoryUser.id == 1).values(removed_at=NOW), "user_removed"),
    (update(MailExternalActor).where(MailExternalActor.id == ACTOR).values(revoked_at=NOW), "no_team"),
    (update(ConversationLink).where(ConversationLink.id == 1).values(owner_user_id=2), "no_team"),
    (update(MailExternalActor).where(MailExternalActor.id == ACTOR).values(owner_user_id=None), "no_team"),
    (delete(TeamDirector).where(TeamDirector.user_id == 1), "no_team"),
    (update(AgentTeamPreset).where(AgentTeamPreset.id < 3).values(supervisor_actor_id=None), "no_team"),
], ids=["link", "user", "revoked", "other owner", "no owner", "not a Director", "not bound"])
async def test_each_missing_right_refuses_in_one_read(factory, change, refusal):
    async with factory.begin() as db:
        await db.execute(change)
    statements = []
    async with factory() as db:
        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", lambda *args: statements.append(args[2]))
        assert await resolve_link(db, 1, now=NOW) == refusal
    [statement] = statements
    assert statement.startswith("SELECT") and "FOR UPDATE" not in statement
    assert isinstance(await resolved(factory, OTHER_LINK), DeliveryTarget)


async def test_deleting_a_team_cancels(factory):
    async with factory() as db:
        if db.get_bind().dialect.name != "sqlite":
            pytest.skip("A team is deleted only on SQLite")
        await agent_team_service.delete_preset(db, 1)
    assert await chat(factory, 1) == ended("team_lost", replies=False)
    assert await chat(factory, OTHER_LINK) == BEFORE


async def add_session(sessions, **columns) -> int:
    async with sessions.begin() as db:
        record = SupervisorSession(actor_id=ACTOR, owner_user_id=1, preset_id=2, scope_id=1, provider="claude-code",
                                   **{"created_at": NOW, **columns})
        db.add(record)
        await db.flush()
        return record.id


async def test_failed_launch_cancels_nothing(factory):
    """It takes back a binding that it made seconds ago."""
    session = await add_session(factory)
    async with factory() as db:
        await service._record_failure(db, session, 0, BY, "supervisor_spawn_failed", definite=True)
    async with factory() as db:
        assert (await db.get_one(AgentTeamPreset, 2)).supervisor_actor_id is None
    assert await chat(factory, 1) == BEFORE


async def readd(sessions):
    profile = GithubUserProfile(100, "first", None, None, None)
    user = await act(sessions, users.create_user, KEY, github_login="first", display_name="First", role="admin",
                     profile=profile)
    assert user.id == 1
    async with sessions.begin() as db:
        db.add_all([TeamDirector(preset_id=team, user_id=1) for team in (1, 2)])
        await db.flush()
        for team in (1, 2):
            await bind(db, team, ACTOR)


async def test_removed_user_loses_links_and_a_readded_one_has_none(factory):
    await act(factory, users.remove_user, KEY, 1)
    await readd(factory)
    for number in (1, 2):
        # No notice: the team was lost only because the user was removed.
        assert await chat(factory, number) == ended("user_removed", replies=True)
        assert await resolved(factory, number) == "link_removed"
    async with factory() as db:
        rows = await db.scalars(select(ConversationLink).order_by(ConversationLink.id))
        assert [(row.id, row.removed_reason) for row in rows] == [
            (1, "user_removed"), (2, "user_removed"), (OTHER_LINK, None)]


async def test_unused_codes_of_a_removed_user_are_dead_after_readding(factory):
    """Also for a channel where the user never had a chat."""
    codes = await add_codes(factory)
    await act(factory, users.remove_user, KEY, 1)
    assert await live_codes(factory) == {(2, "slack"), (2, "whatsapp")}
    await readd(factory)

    async def redeem(user, channel, number):
        return await act(
            factory, links.redeem_code, channel=channel, account_key="T9", chat_key=f"D{number}", sender_key="U9",
            sender_alt_key=None, external_message_id="9.1", sent_at=NOW, text=codes[user, channel],
            content_kind="text", entry_method="typed", forwarded=False, edited=False, now=NOW)

    assert [await redeem(1, channel, 90) for channel in ("slack", "whatsapp")] == [None, None]
    assert await redeem(2, "whatsapp", 91)
    codes = await add_codes(factory)
    assert await redeem(1, "whatsapp", 90)  # a new code works


@pytest.mark.parametrize("actor", [OTHER_ACTOR, ACTOR, None])
async def test_admin_rebinding_a_team_cancels(factory, actor):
    """The same Supervisor again changes nothing."""
    async with factory() as db:
        await binding.bind_supervisor(db, 1, actor_id=actor, grace_seconds=60, set_grace=True, now=NOW)
    expected = BEFORE if actor == ACTOR else ended("team_lost", replies=False)
    assert await chat(factory, 1) == expected
    assert await chat(factory, OTHER_LINK) == BEFORE


@pytest.mark.parametrize("pasted, end", [(False, "failed"), (True, "may_not_have_arrived")])
async def test_delivering_row_is_marked(factory, pasted, end):
    """The delivery ends it. The first reason stays."""
    await act(factory, bind, 1, None)
    await act(factory, unlink, 1, LATER)
    async with factory.begin() as db:
        row = await db.scalar(select(ConversationMessage).where(
            ConversationMessage.link_id == 1, ConversationMessage.state == "delivering"))
        assert (row.cancel_requested_at, row.cancel_reason) == (NOW, "team_lost")
        assert await states.end_delivery(db, row.id, delivered=False, paste_started=pasted, now=LATER) == end
    assert (await chat(factory, 1))["messages"][1] == end


@pytest.mark.parametrize("change, reason", [((bind, 1, None), "team_lost"), ((unlink, 1), "link_removed")])
async def test_confirmed_but_unclaimed_is_cancelled(factory, change, reason):
    """A claimed one was used already."""
    await act(factory, *change)
    async with factory() as db:
        rows = (await db.scalars(select(ConversationConfirmation).order_by(ConversationConfirmation.id).limit(5))).all()
    assert [(row.state, row.cancel_reason) for row in rows[3:]] == [("cancelled", reason), ("claimed", None)]


@pytest.mark.parametrize("team, checked, via, started, situation", [
    (1, 29, "token", None, "outside"),
    (2, 29, "token", None, "outside"),
    (1, 30, "token", None, "ended"),
    (1, None, "token", None, "ended"),
    (1, 1, "pane", None, "ended"),
    (3, 1, "token", None, "ended"),
    (1, 5, "token", 6, "outside"),
    (1, 5, "token", 5, "ended"),
    (1, 5, "token", 4, "ended"),
], ids=["recent", "second team", "too old", "never", "from the factory", "team of another", "after the last session",
        "with its start", "before the last session"])
async def test_outside_needs_a_recent_check_in(factory, team, checked, via, started, situation):
    """The numbers are minutes ago. The grace is 30 minutes."""
    def ago(minutes):
        return None if minutes is None else NOW - timedelta(minutes=minutes)

    async with factory.begin() as db:
        await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == team).values(
            supervisor_checked_at=ago(checked), supervisor_checkin_via=via, supervisor_next_check_at=ago(checked)))
    if started is not None:
        for start in (started, 50):  # the newest start counts
            await add_session(factory, state="stopped", created_at=ago(start), ended_at=ago(0))
    assert await resolved(factory) == DeliveryTarget(1, ACTOR, None, situation)


@pytest.mark.parametrize("state", ["running", "starting", "stopping"])
async def test_active_session_is_the_target(factory, state):
    """It goes before a check-in from outside."""
    async with factory.begin() as db:
        await db.execute(update(AgentTeamPreset).values(supervisor_checked_at=LATER, supervisor_next_check_at=LATER))
    session = await add_session(factory, state=state)
    target = await resolved(factory, now=LATER)
    assert (target.session.id, target.situation) == (session, state)


@pytest.mark.parametrize("checked, situation", [(None, "ended"), (-1, "ended"), (1, "outside")],
                         ids=["never", "before", "after"])
async def test_lost_launch_with_an_open_pane_is_no_target(factory, checked, situation):
    """It has no end time, because its pane still holds the place (#3026). The numbers are minutes from its start."""
    session = await add_session(factory, state="starting")
    now = NOW + timedelta(minutes=2)
    if checked is not None:
        when = NOW + timedelta(minutes=checked)
        async with factory.begin() as db:
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == 1).values(
                supervisor_checked_at=when, supervisor_checkin_via="token", supervisor_next_check_at=when))
    async with factory() as db:
        name = service.session_name(await db.get_one(SupervisorSession, session))
        await reconcile.reconcile_all(db, probe=SimpleNamespace(panes=lambda: {name: [("%1", 1)]}), now=now)
    async with factory() as db:
        lost = await db.get_one(SupervisorSession, session)
    assert (lost.state, lost.ended_at) == ("lost", None)
    assert await resolved(factory, now=now) == DeliveryTarget(1, ACTOR, None, situation)


@pytest.mark.parametrize("change", [
    (users.remove_director, KEY, 1, 1), (users.remove_user, KEY, 1), (bind, 1, None), (unlink, 1)],
    ids=["director", "user", "binding", "link"])
async def test_rolled_back_change_cancels_nothing(factory, change):
    codes = await add_codes(factory)
    function, *args = change
    async with factory() as db:
        await function(db, *args)
        await db.rollback()
    assert await chat(factory, 1) == BEFORE and await live_codes(factory) == set(codes)
    assert isinstance(await resolved(factory), DeliveryTarget)


async def test_cancelling_needs_one_target(factory):
    for target in ({}, {"link_id": 1, "actor_id": ACTOR}):
        with pytest.raises(ValueError, match="^conversation_cancel_needs_one_target$"):
            await act(factory, cancel_for, reason="team_lost", now=NOW, **target)
