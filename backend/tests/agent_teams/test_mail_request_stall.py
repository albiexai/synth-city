"""Unanswered explicit requests are visible on the team summary and the Supervisor check-in (#752).

The signal is a pending context_request or handoff, addressed to an idle member of the team, older
than a configurable threshold. A view that was truncated or could not be proven is never complete.
Native activity is faked in every test; none reads /proc or depends on a host PID.
"""
import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import sqlite3

from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.database import (
    AgentPaneBinding,
    AgentTeamPreset,
    AgentTeamSlot,
    GithubTeamProgress,
    GithubWorkItem,
    MailAgentSession,
    MailExternalActor,
    MailMessage,
    MailReceipt,
    MailTeamMember,
    TeamGithubScope,
)
from app.models.schemas import AgentActivityObservation, MailMessageCreate
from app.services.agent_mail_service import agent_mail_service
from app.services.mail_request_stall_service import MailRequestStallService

THRESHOLD = 1200
# With this setting the file runs on PostgreSQL, without it on SQLite.
POSTGRES = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", "")
sqlite_only = pytest.mark.skipif(bool(POSTGRES), reason="Uses a tool or a row that only SQLite has")
postgresql_only = pytest.mark.skipif(
    not POSTGRES, reason="Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated PostgreSQL database")


@asynccontextmanager
async def fresh_db(directory):
    """A database of its own at ``directory / 'stall.db'``, for one variant of a folded test."""
    directory.mkdir(parents=True, exist_ok=True)
    schema = f"stall_{uuid4().hex}"
    options = {"connect_args": {"server_settings": {"search_path": schema}}} if POSTGRES else {}
    engine = create_async_engine(POSTGRES or f"sqlite+aiosqlite:///{directory / 'stall.db'}", **options)
    async with engine.begin() as conn:
        if POSTGRES:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        if POSTGRES:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


@pytest_asyncio.fixture
async def db(tmp_path):
    async with fresh_db(tmp_path) as session:
        yield session


@pytest.fixture(autouse=True)
def threshold(monkeypatch):
    monkeypatch.setattr(settings, "mail_request_unanswered_seconds", THRESHOLD)


class _StallClock:
    def __init__(self):
        self.now = 100.0

    def time(self):
        return self.now

    async def wait_for(self, awaitable, *, timeout):
        deadline = self.now + timeout
        result = await awaitable
        if self.now >= deadline:
            raise TimeoutError
        return result


@pytest.fixture
def stall_clock(monkeypatch):
    from app.services import agent_team_summary_service as summary_module
    from app.services import mail_request_stall_service as stall_module

    # Only the services' budget arithmetic uses virtual time. SQLite and the
    # test event loop stay real; individual read hooks advance the clock.
    clock = _StallClock()
    virtual_asyncio = SimpleNamespace(get_running_loop=lambda: clock, wait_for=clock.wait_for)
    monkeypatch.setattr(summary_module, "asyncio", virtual_asyncio)
    monkeypatch.setattr(stall_module, "asyncio", virtual_asyncio)
    return clock


async def make_team(db, name="Stall", members=3):
    """A preset with one slot and one member per name L1, C1, R1, ..."""
    team = AgentTeamPreset(name=name, description="Stall visibility.")
    db.add(team)
    await db.flush()
    people = []
    for index in range(members):
        slot = AgentTeamSlot(preset_id=team.id, display_name=f"{name}-S{index}", provider="codex-cli",
                             repo_path="/private/repo", repo_id="private", repo_name="repo")
        db.add(slot)
        await db.flush()
        member = MailTeamMember(identity_key=f"slot:{name}:{index}", repo_id="r", repo_path="/r", repo_name="r",
                                display_name=f"{name}-M{index}", participant_kind="team_slot",
                                team_preset_id=team.id, team_slot_id=slot.id)
        db.add(member)
        await db.flush()
        people.append(SimpleNamespace(member=member, slot=slot, id=member.id, name=member.display_name))
    await db.commit()
    return team, people


async def add_request(db, sender, recipient, *, age=THRESHOLD, kind="context_request", status="pending",
                      payload=None, thread=None, actor=None, subject="PRIVATE-SUBJECT", base=None):
    row = MailMessage(
        kind=kind, sender_member_id=None if actor else sender.id, sender_actor_id=actor.id if actor else None,
        recipient_member_id=recipient.id, thread_root_id=thread, request_status=status, payload=payload,
        subject=subject, body_markdown="PRIVATE-BODY", audience_type="member", audience_id=str(recipient.id),
        created_at=(base or datetime.utcnow()) - timedelta(seconds=age))
    db.add(row)
    await db.flush()
    db.add(MailReceipt(message_id=row.id, member_id=recipient.id))
    await db.flush()
    return row


async def add_reply(db, sender, thread, *, kind="message", after=None):
    row = MailMessage(kind=kind, sender_member_id=sender.id, thread_root_id=thread, body_markdown="reply",
                      audience_type="member", audience_id=str(sender.id))
    db.add(row)
    await db.flush()
    return row


def states(people, **by_index):
    return {person.slot.id: by_index.get(f"p{index}", "idle") for index, person in enumerate(people)}


async def observe(db, team, native_states, *, ok=True, service=None, now=None):
    stall = service or MailRequestStallService()
    return await stall.observe(db, team.id, now=now or datetime.now(timezone.utc), native_states=native_states,
                               native_ok=ok)


def ids(view):
    return [item.request_id for item in view.items]


@pytest.mark.asyncio
async def test_work_item_request_view_keeps_linked_and_unbound_requests(db):
    team, (sender, recipient, other_recipient) = await make_team(db)
    target, other = 101, 102
    own = await add_request(db, sender, recipient, payload={"work_item_id": target})
    unbound = await add_request(db, sender, recipient, kind="handoff")
    legacy = await add_request(db, sender, recipient, payload={"work_item_id": str(other)})
    unrelated = await add_request(db, sender, other_recipient, payload={"work_item_id": other})
    await db.commit()
    own_id = own.id
    own_ids = {own.id, unbound.id, legacy.id}
    unrelated_id = unrelated.id
    team_id = team.id
    native_states = states((sender, recipient, other_recipient))
    stall = MailRequestStallService()
    observed = await stall.observe(db, team_id, now=datetime.now(timezone.utc),
        native_states=native_states, native_ok=True, work_item_id=target)
    assert observed.complete
    assert set(ids(observed)) == own_ids
    full = await observe(db, await db.get(AgentTeamPreset, team_id), native_states)
    assert full.complete
    assert set(ids(full)) == own_ids | {unrelated_id}

    initial_fence = await stall.request_fence(db, team_id, target)
    await add_reply(db, other_recipient, unrelated_id)
    await db.commit()
    assert await stall.request_fence(db, team_id, target) == initial_fence
    await add_reply(db, recipient, own_id)
    await db.commit()
    assert await stall.request_fence(db, team_id, target) != initial_fence


@pytest.mark.asyncio
async def test_only_a_proven_link_to_another_item_takes_a_request_out_of_an_items_view(db):
    team, (sender, recipient, _) = await make_team(db)
    counted = [None, {}, [101], 7, {"work_item_id": 101}]
    counted += [{"work_item_id": link} for link in (None, "102", "x", 102.0, 102.5, 0, -102, True, [102], {"id": 102})]
    others = [{"work_item_id": link} for link in (102, 1, 2**40)]
    rows = [await add_request(db, sender, recipient, payload=payload) for payload in counted + others]
    await db.commit()
    stall = MailRequestStallService()
    linked = await db.execute(select(MailMessage.id).where(stall.request_scope_filter(101)).order_by(MailMessage.id))
    assert list(linked.scalars()) == [row.id for row in rows[:len(counted)]]
    assert [entry[0] for entry in await stall.request_fence(db, team.id, 101)] == [row.id for row in rows[:len(counted)]]


# --- threshold and recipient state -----------------------------------------------------------

@pytest.mark.asyncio
async def test_threshold_is_inclusive_and_follows_the_setting(tmp_path, monkeypatch):
    # Scenario: the default threshold's edges, then four configured thresholds, each on a database of its own
    # (was test_threshold_edges[3 cases] and test_threshold_follows_the_setting[4 cases]).
    # A fixed clock, so the age is exact: one second below does not count, equal counts.
    edges = [(None, THRESHOLD - 1, False), (None, THRESHOLD, True), (None, THRESHOLD + 1, True)]
    configured = [(60, 61, True), (60, 59, False), (3600, 1300, False), (3600, 3601, True)]
    for n, (seconds, age, reported) in enumerate(edges + configured):
        variant = f"seconds={seconds} age={age}"
        async with fresh_db(tmp_path / f"v{n}") as db:
            with monkeypatch.context() as mp:
                if seconds is not None:
                    mp.setattr(settings, "mail_request_unanswered_seconds", seconds)
                now = datetime.now(timezone.utc)
                team, people = await make_team(db)
                request = await add_request(db, people[0], people[1], age=age, base=now.replace(tzinfo=None))
                await db.commit()
                view = await observe(db, team, states(people), now=now)
                assert (ids(view) == [request.id]) is reported, variant
                if seconds is None:
                    assert view.complete is True and view.reason is None, variant


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_unanswered_request_uses_only_its_teams_override(db):
    now = datetime.now(timezone.utc)
    team, people = await make_team(db)
    other, other_people = await make_team(db, name="Other")
    request = await add_request(db, people[0], people[1], age=120, base=now.replace(tzinfo=None))
    await add_request(db, other_people[0], other_people[1], age=120, base=now.replace(tzinfo=None))
    team.mail_request_unanswered_seconds = 60
    await db.commit()
    assert ids(await observe(db, team, states(people), now=now)) == [request.id]
    assert ids(await observe(db, other, states(other_people), now=now)) == []
    team.mail_request_unanswered_seconds = None
    await db.commit()
    assert ids(await observe(db, team, states(people), now=now)) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_setting_defaults_to_twenty_minutes_and_is_bounded():
    from app.config import Settings

    assert Settings.model_fields["mail_request_unanswered_seconds"].default == 1200
    with pytest.raises(ValueError):
        Settings(mail_request_unanswered_seconds=59)
    with pytest.raises(ValueError):
        Settings(mail_request_unanswered_seconds=86401)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recipient_native_state_classifies_the_request(tmp_path):
    # Scenario: an idle, working, stopped and unknown recipient, then a missing slot, a failed native read and an
    # unbound member, each state on a database of its own (was test_recipient_native_state[4 cases] and
    # test_a_missing_slot_binding_and_a_failed_native_read_are_unknown).
    for state, reported, reason in (("idle", True, None), ("working", False, None),
                                    ("stopped", False, "native_unknown"), ("unknown", False, "native_unknown")):
        async with fresh_db(tmp_path / state) as db:
            team, people = await make_team(db)
            request = await add_request(db, people[0], people[1])
            await db.commit()
            view = await observe(db, team, states(people, p1=state))
            assert (ids(view) == [request.id]) is reported, state
            assert view.reason == reason and view.complete is (reason is None), state
    async with fresh_db(tmp_path / "missing") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.commit()
        missing = states(people)
        missing.pop(people[1].slot.id)
        view = await observe(db, team, missing)
        assert view.items == [] and view.reason == "native_unknown" and not view.complete
        view = await observe(db, team, states(people), ok=False)
        assert view.items == [] and view.reason == "native_unknown" and not view.complete
        people[1].member.team_slot_id = None
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.reason == "native_unknown"
        assert request.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_binding_that_changes_during_the_reads_is_not_a_stable_observation(db):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    service = MailRequestStallService()
    real = service._signatures
    calls = []

    async def drifting(db_, member_ids):
        calls.append(1)
        result = await real(db_, member_ids)
        if len(calls) > 1:
            result = {key: (None, *value[1:]) for key, value in result.items()}
        return result

    service._signatures = drifting
    view = await observe(db, team, states(people), service=service)
    assert view.items == [] and view.reason == "fence_changed" and not view.complete


# --- who and what counts ----------------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_only_requests_addressed_to_this_team_count(db):
    team, people = await make_team(db, "Mine")
    other, strangers = await make_team(db, "Other")
    mine = await add_request(db, people[0], people[1])
    await add_request(db, people[0], strangers[1])
    await add_request(db, strangers[0], strangers[1])
    from_other_team = await add_request(db, strangers[0], people[2])
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [mine.id, from_other_team.id]
    assert {item.requester for item in view.items} == {people[0].name, strangers[0].name}
    assert other.id != team.id


@pytest.mark.asyncio
async def test_status_kind_and_approval_flow_rules(db):
    team, people = await make_team(db)
    pending = await add_request(db, people[0], people[1])
    handoff = await add_request(db, people[0], people[2], kind="handoff")
    await add_request(db, people[0], people[1], status="answered")
    await add_request(db, people[0], people[1], status="superseded")
    await add_request(db, people[0], people[1], kind="handoff", status="acknowledged")
    await add_request(db, people[0], people[1], payload={"approval_request_id": 7, "work_item_id": 3})
    await add_request(db, people[0], people[1], kind="message", status=None)
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [pending.id, handoff.id]
    assert {item.kind for item in view.items} == {"context_request", "handoff"}


@pytest.mark.asyncio
async def test_a_request_pending_for_thirty_days_is_still_reported(db):
    team, people = await make_team(db)
    old = await add_request(db, people[0], people[1], age=30 * 24 * 3600)
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [old.id] and view.items[0].unanswered_seconds >= 30 * 24 * 3600 - 5


# --- clearing ---------------------------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_only_the_addressed_recipients_plain_reply_clears_a_root_request(db):
    team, people = await make_team(db)
    asked, followed_up, third = (await add_request(db, people[0], people[1]),
                                 await add_request(db, people[0], people[1]),
                                 await add_request(db, people[0], people[1]))
    await db.commit()
    await add_reply(db, people[1], asked.id)         # the addressed recipient: clears
    await add_reply(db, people[0], followed_up.id)   # the requester following up: does not clear
    await add_reply(db, people[2], third.id)         # a third member: does not clear
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [followed_up.id, third.id]


@pytest.mark.asyncio
async def test_an_explicit_answer_leaves_pending_and_clears(db):
    team, people = await make_team(db)
    request = await agent_mail_service.send_message(db, MailMessageCreate(
        kind="context_request", sender_member_id=people[0].id, recipient_member_id=people[1].id,
        body_markdown="PRIVATE-BODY"), auto_nudge=False)
    row = await db.get(MailMessage, request.id)
    row.created_at = datetime.utcnow() - timedelta(seconds=THRESHOLD + 5)
    await db.commit()
    assert ids(await observe(db, team, states(people))) == [request.id]
    await agent_mail_service.send_message(db, MailMessageCreate(
        kind="answer", sender_member_id=people[1].id, thread_root_id=request.id, body_markdown="Done."),
        auto_nudge=False)
    assert (await observe(db, team, states(people))).items == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_legacy_reply_by_the_addressee_clears_at_any_depth(tmp_path):
    # Scenario: the addressee's reply one level under the requester's reply, then at depth 2, 5 and 20 beside 40
    # unrelated replies, each on a database of its own (was
    # test_a_legacy_nested_reply_by_the_recipient_clears_the_root_request and
    # test_a_legacy_reply_at_any_depth_clears_even_when_the_sender_has_many_other_replies[3 cases]).
    async with fresh_db(tmp_path / "nested") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        nested_follow_up = await add_reply(db, people[0], request.id)       # requester's reply under the request
        await add_reply(db, people[1], nested_follow_up.id)                 # recipient replies under that reply
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.complete is True
    for depth in (2, 5, 20):
        async with fresh_db(tmp_path / f"depth-{depth}") as db:
            team, people = await make_team(db)
            request = await add_request(db, people[0], people[1])
            unrelated = await add_reply(db, people[2], None)
            await db.flush()
            for _ in range(40):
                await add_reply(db, people[1], unrelated.id)   # the addressee's unrelated replies, older than the chain
            await reply_chain(db, request, people, depth, bottom=people[1])
            await db.commit()
            view = await observe(db, team, states(people))
            assert view.items == [] and view.complete is True and view.reason is None, depth


@sqlite_only
@pytest.mark.asyncio
async def test_a_reply_that_is_not_part_of_the_requests_thread_neither_clears_nor_blocks_the_proof(db):
    # Adapted for the indexed descent: a reply by the addressee under a missing parent cannot belong to
    # the request's thread, so the request is provably unanswered (it used to be unprovable).
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await add_reply(db, people[1], 999999)       # thread id of a message that does not exist
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [request.id] and view.complete is True and view.reason is None


# --- exact-target answers never clear another request (#752, V1 finding 1) ---------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_answer_to_a_nested_request_does_not_clear_the_root_request(db):
    team, people = await make_team(db)
    root = await add_request(db, people[0], people[1])
    nested = await add_request(db, people[2], people[1], thread=root.id)
    await db.commit()
    # The real service stores the answer under the canonical root and records the exact target.
    answer = await agent_mail_service.send_message(db, MailMessageCreate(
        kind="answer", sender_member_id=people[1].id, thread_root_id=nested.id, body_markdown="Done."),
        auto_nudge=False)
    stored = await db.get(MailMessage, answer.id)
    assert stored.thread_root_id == root.id and stored.payload == {"resolves_request_id": nested.id}
    assert (await db.get(MailMessage, nested.id)).request_status == "answered"
    assert (await db.get(MailMessage, root.id)).request_status == "pending"
    view = await observe(db, team, states(people))
    assert ids(view) == [root.id] and view.complete is True and view.reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_keyed_answer_never_clears_and_an_unkeyed_one_does(tmp_path):
    # Scenario: a keyed and a plain legacy answer under an intermediate reply; plain, unkeyed and keyed canonical
    # replies; a keyed answer at depth 6; each on a database of its own (was
    # test_a_legacy_row_that_resolves_another_request_does_not_clear_but_the_same_row_without_it_does,
    # test_plain_and_unkeyed_canonical_replies_still_clear_and_a_keyed_one_does_not and
    # test_a_keyed_answer_at_depth_never_clears).
    async with fresh_db(tmp_path / "legacy-row") as db:
        team, people = await make_team(db)
        keyed, plain = (await add_request(db, people[0], people[1]), await add_request(db, people[0], people[1]))
        await db.flush()
        for root, payload in ((keyed, {"resolves_request_id": 999}), (plain, None)):
            # A requester's reply under the request, then the recipient's answer stored under that reply.
            intermediate = await add_reply(db, people[0], root.id)
            db.add(MailMessage(kind="answer", sender_member_id=people[1].id, thread_root_id=intermediate.id,
                               payload=payload, body_markdown="reply", audience_type="member",
                               audience_id=str(people[1].id)))
        await db.commit()
        view = await observe(db, team, states(people))
        assert ids(view) == [keyed.id] and view.complete is True
    async with fresh_db(tmp_path / "canonical") as db:
        team, people = await make_team(db)
        plain, unkeyed, keyed = [await add_request(db, people[0], people[1]) for _ in range(3)]
        await db.flush()
        await add_reply(db, people[1], plain.id)
        await add_reply(db, people[1], unkeyed.id, kind="answer")
        db.add(MailMessage(kind="answer", sender_member_id=people[1].id, thread_root_id=keyed.id,
                           payload={"resolves_request_id": 999}, body_markdown="reply", audience_type="member",
                           audience_id=str(people[1].id)))
        await db.commit()
        assert ids(await observe(db, team, states(people))) == [keyed.id]
    async with fresh_db(tmp_path / "depth") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        await reply_chain(db, request, people, 6, bottom=people[1], keyed=True)
        await db.commit()
        view = await observe(db, team, states(people))
        assert ids(view) == [request.id] and view.complete is True


# --- legacy nested requests -------------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_nested_pending_requests_keep_the_view_ambiguous(tmp_path):
    # Scenario: two nested requests under a plain root, then a root request with one nested request, each on a
    # database of its own (was test_nested_pending_requests_are_never_entries_and_make_the_view_ambiguous and
    # test_a_root_request_with_a_nested_one_clears_the_root_only).
    async with fresh_db(tmp_path / "two-nested") as db:
        team, people = await make_team(db)
        root = await add_request(db, people[0], people[1], kind="message", status=None, age=10)
        first = await add_request(db, people[0], people[1], thread=root.id)
        second = await add_request(db, people[0], people[1], thread=root.id)
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == []
        assert view.reason == "ambiguous_legacy_request" and view.complete is False
        # A plain reply by the addressed member cannot prove which nested request it answers.
        await add_reply(db, people[1], root.id)
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.reason == "ambiguous_legacy_request"
        # An explicit answer naming one request resolves only that request.
        await agent_mail_service.send_message(db, MailMessageCreate(
            kind="answer", sender_member_id=people[1].id, thread_root_id=first.id, body_markdown="First."),
            auto_nudge=False)
        assert (await db.get(MailMessage, first.id)).request_status == "answered"
        assert (await db.get(MailMessage, second.id)).request_status == "pending"
        view = await observe(db, team, states(people))
        assert view.reason == "ambiguous_legacy_request"
        await agent_mail_service.send_message(db, MailMessageCreate(
            kind="answer", sender_member_id=people[1].id, thread_root_id=second.id, body_markdown="Second."),
            auto_nudge=False)
        view = await observe(db, team, states(people))
        assert view.complete is True and view.reason is None
    async with fresh_db(tmp_path / "root-and-nested") as db:
        team, people = await make_team(db)
        root = await add_request(db, people[0], people[1])
        nested = await add_request(db, people[0], people[1], thread=root.id)
        await db.commit()
        await add_reply(db, people[1], root.id)
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.reason == "ambiguous_legacy_request"
        assert (await db.get(MailMessage, nested.id)).request_status == "pending"


# --- bounds and coverage ----------------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_candidate_bound(tmp_path):
    # Scenario: 64 then 65 unresolved candidates, each on a database of its own (was 2 parametrized cases).
    for count, complete, reason in ((64, True, None), (65, False, "candidate_limit")):
        async with fresh_db(tmp_path / f"count-{count}") as db:
            team, people = await make_team(db)
            for index in range(count):
                # Not yet stalled: they are candidates but never entries, so only the bound matters.
                await add_request(db, people[0], people[1], age=10 + index)
            await db.commit()
            view = await observe(db, team, states(people))
            assert view.complete is complete and view.reason == reason and view.items == [], count


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_entry_cap_reports_the_oldest_sixteen_and_counts_the_omitted(db):
    team, people = await make_team(db)
    made = [await add_request(db, people[0], people[1], age=THRESHOLD + 100 - index) for index in range(17)]
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [row.id for row in made[:16]]
    assert view.reason == "entry_limit" and view.omitted_count == 1 and not view.complete


@pytest.mark.asyncio
async def test_old_plain_answered_requests_never_hide_a_newer_unanswered_one(db):
    team, people = await make_team(db)
    for index in range(64):
        old = await add_request(db, people[0], people[1], age=THRESHOLD + 5000 + index)
        await db.flush()
        await add_reply(db, people[1], old.id)
    newer = await add_request(db, people[0], people[2], age=THRESHOLD + 1)
    await db.commit()
    view = await observe(db, team, states(people))
    assert ids(view) == [newer.id] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_probe_cap_boundary(tmp_path):
    # Scenario: 33 children (the cap) leave the deeper reply unproven; 32 children let it clear; each on a database
    # of its own (was test_a_parent_with_the_probe_cap_of_children_is_unproven_not_a_no_reply and
    # test_thirty_two_children_are_below_the_probe_cap_and_the_deeper_reply_clears).
    # Adapted: the sentinel is now the 33-row cap of one probe of the request's own thread.
    async with fresh_db(tmp_path / "children-33") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        first = await add_reply(db, people[0], request.id)
        for _ in range(32):
            await add_reply(db, people[0], request.id)         # 33 children by the requester under the request
        await add_reply(db, people[1], first.id)               # the addressee's reply sits one level deeper
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.reason == "reply_scan_limit" and not view.complete
    async with fresh_db(tmp_path / "children-32") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        first = await add_reply(db, people[0], request.id)
        for _ in range(31):
            await add_reply(db, people[0], request.id)         # 32 children: one below the probe cap
        await add_reply(db, people[1], first.id)               # the addressee's reply, one level deeper
        await db.commit()
        view = await observe(db, team, states(people))
        assert view.items == [] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_total_reply_budget_stops_before_claiming_no_reply(db):
    # Adapted: the shared 256 rows / 512 reads are spent by descents of the requests' own threads.
    team, people = await make_team(db)
    for index in range(30):
        request = await add_request(db, people[0], people[1], age=THRESHOLD + 1000 - index)
        await db.flush()
        parent = request.id
        for _ in range(20):
            parent = (await add_reply(db, people[0], parent)).id
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.reason == "reply_scan_limit" and not view.complete
    assert len(view.items) <= 16


@pytest.mark.asyncio
async def test_reason_priority_is_fixed(db):
    team, people = await make_team(db)
    for index in range(65):
        await add_request(db, people[0], people[1], age=THRESHOLD + index)
    await db.commit()
    # candidate_limit beats native_unknown, which beats entry_limit.
    assert (await observe(db, team, states(people, p1="unknown"))).reason == "candidate_limit"
    team2, people2 = await make_team(db, "Second")
    for index in range(17):
        await add_request(db, people2[0], people2[1], age=THRESHOLD + 100 + index)
    await add_request(db, people2[0], people2[2], age=THRESHOLD + 5)
    await db.commit()
    assert (await observe(db, team2, states(people2, p2="stopped"))).reason == "native_unknown"
    assert (await observe(db, team2, states(people2))).reason == "entry_limit"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_slow_observation_times_out_into_an_incomplete_view(db):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    service = MailRequestStallService()
    service.deadline_seconds = 0.05

    async def hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    service._candidates = hang
    view = await observe(db, team, states(people), service=service)
    assert view.items == [] and view.reason == "stall_timeout" and not view.complete


def slow_phases(service, states_by_slot, clock, native=0.0, mail=0.0):
    """Only the two phases are slow; everything else is the real projection."""
    async def native_phase(db, preset_id):
        clock.now += native
        return states_by_slot, True, None

    original = service._observe

    async def mail_phase(*args):
        clock.now += mail
        return await original(*args)

    service._native_states = native_phase
    service._observe = mail_phase


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_native_and_mail_phases_share_one_deadline(db, stall_clock):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    service = MailRequestStallService()
    service.deadline_seconds = 0.25
    slow_phases(service, states(people), stall_clock, native=0.1875, mail=0.1875)
    view = await service.projection(db, team.id)
    assert stall_clock.now == 100.375  # Neither phase timed out before it ran.
    assert view.items == [] and view.reason == "stall_timeout" and not view.complete


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_three_busy_unaddressed_members_do_not_break_a_recipient_fence(db, monkeypatch):
    from app.services import agent_activity_service as activity

    team, people = await make_team(db, members=4)
    recipient = people[3]
    request = await add_request(db, people[0], recipient, age=THRESHOLD + 60)
    await db.commit()
    request_id = request.id
    calls = 0

    async def changing_inputs(db, preset_id, max_rows=None, identity=None):
        nonlocal calls
        calls += 1
        if identity is not None:
            identity.update({person.slot.id: (person.id, ()) for person in people})
        return [(person.slot.id, calls if person is not recipient else 0) for person in people]

    async def native(db, preset_id, *, input_fence, **kwargs):
        input_fence.update({entry[0]: entry for entry in await changing_inputs(db, preset_id)})
        return SimpleNamespace(slots=[SimpleNamespace(slot_id=person.slot.id,
            state="idle" if person is recipient else "working") for person in people])

    monkeypatch.setattr(activity, "_team_inputs", changing_inputs)
    monkeypatch.setattr(activity, "observe_team", native)
    view = await MailRequestStallService().projection(db, team.id)
    assert calls >= 3
    assert view.complete and view.reason is None
    assert ids(view) == [request_id]


@pytest.mark.asyncio
async def test_two_phases_inside_the_budget_are_complete_and_listed(db, stall_clock):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.commit()
    service = MailRequestStallService()
    service.deadline_seconds = 0.25
    slow_phases(service, states(people), stall_clock, native=0.0625, mail=0.0625)
    view = await service.projection(db, team.id)
    assert ids(view) == [request.id] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_exhausted_budget_before_the_mail_phase_is_incomplete_and_leaves_no_transaction(db, stall_clock):
    from sqlalchemy import select

    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    await db.execute(select(MailMessage.id).limit(1))
    assert db.in_transaction()
    service = MailRequestStallService()
    service.deadline_seconds = 0.125
    slow_phases(service, states(people), stall_clock, native=0.25, mail=0.125)
    view = await service.projection(db, team.id)
    assert stall_clock.now == 100.25  # The expired budget prevented the mail phase.
    assert view.items == [] and view.reason == "stall_timeout" and not view.complete
    assert not db.in_transaction()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_absolute_deadline_that_has_already_passed_is_the_incomplete_view(db):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    past = asyncio.get_running_loop().time() - 1
    view = await MailRequestStallService().observe(
        db, team.id, now=datetime.now(timezone.utc), native_states=states(people), native_ok=True, deadline=past)
    assert view.items == [] and view.reason == "stall_timeout" and not view.complete


# --- native provenance: the idle evidence belongs to the current addressee and is revalidated (F2) ----

async def bind_session(db, team, person, *, pid, cwd, member=None):
    """A real pane binding and authenticated session row; only the native observation leaf is faked."""
    owner = member or person.member
    db.add(AgentPaneBinding(pane_pid=pid, pane_proc_start="fixture-start", slot_id=person.slot.id,
                            preset_id=team.id))
    db.add(MailAgentSession(member_id=owner.id, provider="codex-cli", source="mcp", session_key=f"session-{pid}",
                            cwd=cwd, team_preset_id=team.id, team_slot_id=person.slot.id,
                            capability_token_hash="synthetic-hash", bound_pane_pid=pid,
                            bound_pane_proc_start="fixture-start"))
    await db.commit()


def idle_when_bound(monkeypatch):
    def native(slot_id, provider, session_id, bindings, ambiguous, now, **kwargs):
        return AgentActivityObservation(slot_id=slot_id, state="idle" if bindings else "unknown",
                                        reason="synthetic-native-observation", observed_at=now)

    monkeypatch.setattr("app.services.agent_activity_service._observe", native)


def after_legacy_scan(monkeypatch, service, action):
    """Run ``action`` once the mail reads of the view are under way."""
    original = service._legacy_reply_clears

    async def wrapped(*args):
        result = await original(*args)
        await action()
        return result

    monkeypatch.setattr(service, "_legacy_reply_clears", wrapped)


async def replace_member(db, team, person, *, key="replacement"):
    """A newer member row for the same slot: the slot's current member from now on."""
    replacement = MailTeamMember(identity_key=f"slot:{key}", repo_id="r", repo_path="/r", repo_name="r",
                                 display_name=key, participant_kind="team_slot", team_preset_id=team.id,
                                 team_slot_id=person.slot.id,
                                 updated_at=person.member.updated_at + timedelta(seconds=10))
    db.add(replacement)
    await db.commit()
    return replacement


async def change_slot_session(db, person):
    person.slot.launch_options = {"session_id": "changed-native-conversation"}
    await db.commit()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_stable_bound_addressee_is_listed_and_complete(db, monkeypatch):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.commit()
    await bind_session(db, team, people[1], pid=19000, cwd="/current-workspace")
    idle_when_bound(monkeypatch)
    view = await MailRequestStallService().projection(db, team.id)
    assert ids(view) == [request.id] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_native_inputs_that_change_during_the_mail_reads_are_not_idle_evidence(db, monkeypatch):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    await bind_session(db, team, people[1], pid=19002, cwd="/current-workspace")
    idle_when_bound(monkeypatch)
    service = MailRequestStallService()
    after_legacy_scan(monkeypatch, service, lambda: change_slot_session(db, people[1]))
    view = await service.projection(db, team.id)
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_summary_also_revalidates_the_native_inputs_after_the_mail_reads(db, monkeypatch):
    from app.services.mail_request_stall_service import mail_request_stall_service

    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    await bind_session(db, team, people[1], pid=19003, cwd="/current-workspace")
    idle_when_bound(monkeypatch)
    after_legacy_scan(monkeypatch, mail_request_stall_service, lambda: change_slot_session(db, people[1]))
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"
    assert not [item for item in summary.attention if item.code == "unanswered_request"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_summary_lists_a_stable_bound_addressee(db, monkeypatch):
    team, people = await make_team(db)
    request_id = (await add_request(db, people[0], people[1])).id
    await db.commit()
    await bind_session(db, team, people[1], pid=19004, cwd="/current-workspace")
    idle_when_bound(monkeypatch)
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)
    view = summary.supervisor_observation.unanswered_requests
    assert [item.request_id for item in view.items] == [request_id] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_old_addressee_does_not_borrow_the_replacement_members_idle_session(db, monkeypatch):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    replacement = await replace_member(db, team, people[1])
    await bind_session(db, team, people[1], pid=19001, cwd="/replacement-workspace", member=replacement)
    idle_when_bound(monkeypatch)
    view = await MailRequestStallService().projection(db, team.id)
    assert request.id not in ids(view) and view.complete is False and view.reason == "native_unknown"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_replaced_addressee_is_native_unknown_even_without_a_fence(db):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await replace_member(db, team, people[1])
    view = await observe(db, team, states(people))
    assert request.id not in ids(view) and view.complete is False and view.reason == "native_unknown"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_replaced_addressee_is_not_reply_scanned_as_if_it_were_proven_idle(db, monkeypatch):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await replace_member(db, team, people[1])
    service = MailRequestStallService()
    scans = []
    original = service._legacy_reply_clears

    async def spy(*args):
        scans.append(args[1].id)
        return await original(*args)

    monkeypatch.setattr(service, "_legacy_reply_clears", spy)
    view = await observe(db, team, states(people), service=service)
    assert scans == [] and view.reason == "native_unknown" and view.items == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_replacement_that_appears_during_the_mail_reads_is_caught_by_the_final_recheck(db, monkeypatch):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.commit()
    service = MailRequestStallService()
    after_legacy_scan(monkeypatch, service, lambda: replace_member(db, team, people[1]))
    view = await observe(db, team, states(people), service=service)
    assert request.id not in ids(view) and view.complete is False and view.reason == "fence_changed"


# --- one coherent, fresh and identity-bound native observation (F2, revision C2a) --------------------
# Concurrent changes come from a SECOND connection: only another connection moves SQLite's data version.

def second_session(db):
    return async_sessionmaker(db.bind, expire_on_commit=False)()


def raw_update_launch_options(db, slot_id, value):
    """A change committed by a separate raw sqlite connection (synchronous, usable inside a sync builder)."""
    connection = sqlite3.connect(db.bind.url.database)
    try:
        connection.execute(f"UPDATE {AgentTeamSlot.__tablename__} SET launch_options = ? WHERE id = ?",
                           (json.dumps({"session_id": value}), slot_id))
        connection.commit()
    finally:
        connection.close()


async def commit_new_current_member(db, team, person, *, pid, cwd):
    """A newer member row plus a NEW authenticated session for the same provider, pane, start and cwd."""
    async with second_session(db) as other:
        member = MailTeamMember(identity_key=f"slot:final-{pid}", repo_id="r", repo_path="/r", repo_name="r",
                                display_name="final", participant_kind="team_slot", team_preset_id=team.id,
                                team_slot_id=person.slot.id,
                                updated_at=person.member.updated_at + timedelta(seconds=30))
        other.add(member)
        await other.flush()
        other.add(MailAgentSession(member_id=member.id, provider="codex-cli", source="mcp",
                                   session_key=f"session-final-{pid}", cwd=cwd, team_preset_id=team.id,
                                   team_slot_id=person.slot.id, capability_token_hash="synthetic-hash",
                                   bound_pane_pid=pid, bound_pane_proc_start="fixture-start"))
        await other.commit()


async def commit_new_session_same_member(db, team, person, *, pid, cwd):
    """The old session is closed and a new authenticated session of the SAME member takes the binding."""
    async with second_session(db) as other:
        await other.execute(update(MailAgentSession).where(MailAgentSession.member_id == person.member.id)
                            .values(closed_at=datetime.utcnow()))
        other.add(MailAgentSession(member_id=person.member.id, provider="codex-cli", source="mcp",
                                   session_key=f"session-new-{pid}", cwd=cwd, team_preset_id=team.id,
                                   team_slot_id=person.slot.id, capability_token_hash="synthetic-hash",
                                   bound_pane_pid=pid, bound_pane_proc_start="fixture-start"))
        await other.commit()


class Gate:
    def __init__(self):
        self.armed = False
        self.fired = 0


def arm_after_names(monkeypatch, service, gate):
    original = service._names

    async def wrapped(*args):
        result = await original(*args)
        gate.armed = True
        return result

    monkeypatch.setattr(service, "_names", wrapped)


def act_before_first_input_read(monkeypatch, gate, action):
    """Run ``action`` once, just before the first native input read after the names were read."""
    from app.services import agent_activity_service as activity

    original = activity._team_inputs

    async def wrapped(*args, **kwargs):
        if gate.armed and not gate.fired:
            gate.fired = 1
            await action()
        return await original(*args, **kwargs)

    monkeypatch.setattr(activity, "_team_inputs", wrapped)


async def inputs_of(db, team):
    from app.services import agent_activity_service as activity

    return await activity._team_inputs(db, team.id, 256)


async def bound_fixture(db, monkeypatch, *, pid):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    await bind_session(db, team, people[1], pid=pid, cwd="/same-workspace")
    idle_when_bound(monkeypatch)
    return team, people


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_newer_member_with_a_new_matching_session_after_the_names_read_is_not_old_evidence(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19501)
    service = MailRequestStallService()
    gate, before = Gate(), await inputs_of(db, team)

    async def act():
        await commit_new_current_member(db, team, people[1], pid=19501, cwd="/same-workspace")
        assert await inputs_of(db, team) == before     # the native input tuple cannot see the change

    arm_after_names(monkeypatch, service, gate)
    act_before_first_input_read(monkeypatch, gate, act)
    view = await service.projection(db, team.id)
    assert gate.fired == 1
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_new_session_of_the_same_member_after_the_names_read_is_not_old_evidence(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19502)
    service = MailRequestStallService()
    gate, before = Gate(), await inputs_of(db, team)

    async def act():
        await commit_new_session_same_member(db, team, people[1], pid=19502, cwd="/same-workspace")
        assert await inputs_of(db, team) == before

    arm_after_names(monkeypatch, service, gate)
    act_before_first_input_read(monkeypatch, gate, act)
    view = await service.projection(db, team.id)
    assert gate.fired == 1
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@sqlite_only
@pytest.mark.asyncio
async def test_an_input_change_before_the_final_read_changes_the_fence(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19503)
    service = MailRequestStallService()
    gate = Gate()
    arm_after_names(monkeypatch, service, gate)
    act_before_first_input_read(monkeypatch, gate,
                                lambda: asyncio.sleep(0, raw_update_launch_options(db, people[1].slot.id, "changed-1")))
    view = await service.projection(db, team.id)
    assert gate.fired == 1
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@sqlite_only
@pytest.mark.asyncio
async def test_a_change_between_the_builders_component_reads_discards_the_attempt(db, monkeypatch):
    from app.services import agent_activity_service as activity

    team, people = await bound_fixture(db, monkeypatch, pid=19504)
    service = MailRequestStallService()
    gate, calls = Gate(), []
    arm_after_names(monkeypatch, service, gate)
    original = activity._inputs_from_rows

    def mid_read(*args, **kwargs):
        if gate.armed:
            calls.append(1)
            if len(calls) == 1:     # the rows were read; another connection commits before they are used
                raw_update_launch_options(db, people[1].slot.id, "changed-between-reads")
        return original(*args, **kwargs)

    monkeypatch.setattr(activity, "_inputs_from_rows", mid_read)
    view = await service.projection(db, team.id)
    assert len(calls) >= 2                      # the first attempt was discarded and read again
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@sqlite_only
@pytest.mark.asyncio
async def test_three_incoherent_attempts_fail_closed(db, monkeypatch):
    from app.services import agent_activity_service as activity

    team, people = await bound_fixture(db, monkeypatch, pid=19505)
    service = MailRequestStallService()
    gate, calls = Gate(), []
    arm_after_names(monkeypatch, service, gate)
    original = activity._inputs_from_rows

    def always_changing(*args, **kwargs):
        if gate.armed:
            calls.append(1)
            raw_update_launch_options(db, people[1].slot.id, f"changed-{len(calls)}")
        return original(*args, **kwargs)

    monkeypatch.setattr(activity, "_inputs_from_rows", always_changing)
    view = await service.projection(db, team.id)
    assert len(calls) == 3
    assert view.items == [] and view.complete is False and view.reason == "inputs_changing"


def _freeze_failed_capture_clock(monkeypatch):
    from app.services import mail_request_stall_service as stall_module

    async def await_without_timer(awaitable, *, timeout):
        return await awaitable

    # These cases classify capture failures. Keep pytest and SQLite on the real loop.
    loop = SimpleNamespace(time=lambda: 100.0)
    virtual_asyncio = SimpleNamespace(get_running_loop=lambda: loop, wait_for=await_without_timer)
    monkeypatch.setattr(stall_module, "asyncio", virtual_asyncio)
    return virtual_asyncio


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [
    [ValueError("activity_context_limit"), OSError("read failed")],
    [TimeoutError("baseline capture timed out")],
], ids=["errors", "timeout"])
async def test_a_failed_early_projection_capture_is_untrusted_and_never_replaced(tmp_path, monkeypatch, failures):
    # Scenario: The projection's first native capture fails (ValueError, OSError) or times out.
    # The two injected errors enter the same first-capture handler and share this case; the timeout is its own case.
    # Each injection runs on its own database and patches (was 3 parametrized cases).
    case = _case_a_failed_early_projection_capture_is_untrusted_and_never_replaced
    for n, failure in enumerate(failures):
        async with fresh_db(tmp_path / f"v{n}") as db:
            with monkeypatch.context() as mp:
                try:
                    await case(db, mp, failure)
                except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                    error.add_note(f"case: {case.__name__}, failure: {failure!r}")
                    raise


async def _case_a_failed_early_projection_capture_is_untrusted_and_never_replaced(db, monkeypatch, failure):
    team, people = await bound_fixture(db, monkeypatch, pid=19506)
    service = MailRequestStallService()
    _freeze_failed_capture_clock(monkeypatch)
    original, calls = service._coherent_snapshot, []

    async def failing(*args):
        calls.append(1)
        if len(calls) == 1:
            raise failure
        return await original(*args)

    monkeypatch.setattr(service, "_coherent_snapshot", failing)
    view = await service.projection(db, team.id)
    assert len(calls) == 1                       # no replacement baseline was ever taken
    assert view.items == [] and view.complete is False
    assert view.reason == ("stall_timeout" if isinstance(failure, TimeoutError) else "native_unknown")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_identity_argument_does_not_change_the_native_inputs(db, monkeypatch):
    from app.services import agent_activity_service as activity

    team, people = await bound_fixture(db, monkeypatch, pid=19507)
    identity = {}
    with_identity = await activity._team_inputs(db, team.id, 256, identity=identity)
    assert with_identity == await activity._team_inputs(db, team.id, 256)
    session_ids = (await db.execute(select_session_ids(people[1]))).scalars().all()
    assert identity[people[1].slot.id] == (people[1].member.id, tuple(sorted(session_ids)))
    assert identity[people[0].slot.id] == (people[0].member.id, ())


def select_session_ids(person):
    from sqlalchemy import select

    return select(MailAgentSession.id).where(MailAgentSession.member_id == person.member.id)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_commit_by_the_same_connection_does_not_discard_a_snapshot(db, monkeypatch):
    from app.services import agent_activity_service as activity

    team, people = await bound_fixture(db, monkeypatch, pid=19508)
    service = MailRequestStallService()
    original, calls = activity._team_inputs, []

    async def own_commit(*args, **kwargs):
        calls.append(1)
        result = await original(*args, **kwargs)
        await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == people[0].slot.id)
                         .values(display_name="renamed by this connection"))
        await db.commit()
        return result

    monkeypatch.setattr(activity, "_team_inputs", own_commit)
    inputs, identity = await service._coherent_snapshot(db, team.id)
    assert len(calls) == 1 and identity[people[1].slot.id][0] == people[1].member.id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_snapshot_attempt_is_pinned_to_one_physical_connection(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19509)
    service = MailRequestStallService()
    seen = []
    original = service._pinned_driver

    async def spy(session):
        driver = await original(session)
        seen.append(driver)
        return driver

    monkeypatch.setattr(service, "_pinned_driver", spy)
    await service._coherent_snapshot(db, team.id)
    assert len(seen) >= 2 and all(driver is seen[0] for driver in seen)

    # A different physical connection at the end of an attempt is never accepted.
    calls = []

    async def swapping(session):
        driver = await original(session)
        calls.append(1)
        return driver if len(calls) % 2 == 1 else object()

    monkeypatch.setattr(service, "_pinned_driver", swapping)
    with pytest.raises(ValueError):
        await service._coherent_snapshot(db, team.id)


@pytest.mark.invariant
@sqlite_only
@pytest.mark.asyncio
async def test_an_open_transaction_pinning_an_old_snapshot_is_never_certified(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19510)
    team_id, slot_id = team.id, people[1].slot.id
    await db.execute(text("PRAGMA journal_mode=WAL"))
    service = MailRequestStallService()
    await db.execute(text("BEGIN"))
    await db.execute(text("SELECT count(*) FROM mail_messages"))       # the read transaction pins a snapshot
    raw_update_launch_options(db, slot_id, "committed-by-another-connection")
    with pytest.raises(ValueError):
        await service._coherent_snapshot(db, team_id)
    await db.rollback()
    inputs, identity = await service._coherent_snapshot(db, team_id)    # fresh again after the rollback
    assert slot_id in identity


@postgresql_only
@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [{}, {"work_item_id": 101}], ids=["team", "one item"])
async def test_a_postgresql_snapshot_is_one_committed_state_and_leaves_the_callers_transaction(db, monkeypatch, scoped):
    from app.services import agent_activity_service as activity

    team, people = await bound_fixture(db, monkeypatch, pid=19511)
    service, original, read = MailRequestStallService(), activity._team_inputs, []

    async def commit_between_two_reads(session, *args, **kwargs):
        read.append(await original(session, *args, **kwargs))
        async with second_session(db) as other:
            await other.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == people[1].slot.id)
                                .values(launch_options={"session_id": f"changed-{len(read)}"}))
            await other.commit()
        read.append(await original(session, *args, **kwargs))
        return read[-1]

    monkeypatch.setattr(activity, "_team_inputs", commit_between_two_reads)
    await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == team.id).values(description="not committed"))
    first, _ = await service._coherent_snapshot(db, team.id, **scoped)
    second, _ = await service._coherent_snapshot(db, team.id, **scoped)
    assert read[0] == read[1] and read[2] == read[3] and first != second
    assert db.bind.pool.checkedout() == 1                 # only the caller's connection is in use
    assert await db.scalar(select(AgentTeamPreset.description)) == "not committed"

    # Without the isolation each query has a snapshot of its own. The read refuses to certify them.
    connection = AsyncSession.connection
    with monkeypatch.context() as without_isolation:
        without_isolation.setattr(AsyncSession, "connection", lambda self, **_: connection(self))
        with pytest.raises(ValueError):
            await service._coherent_snapshot(db, team.id, **scoped)

    async def end_the_transaction(session, *args, **kwargs):
        result = await original(session, *args, **kwargs)
        await (await service._pinned_driver(session)).execute(
            "ROLLBACK; SET default_transaction_isolation TO 'repeatable read'")
        return result

    # The same when the transaction ended early, also on a server that has this isolation as its default.
    monkeypatch.setattr(activity, "_team_inputs", end_the_transaction)
    with pytest.raises(ValueError):
        await service._coherent_snapshot(db, team.id, **scoped)
    assert db.bind.pool.checkedout() == 1


# --- the summary takes its identity baseline before its native await (F2, revision C2b) -------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_member_replaced_between_the_summarys_native_await_and_the_stall_view_is_not_old_evidence(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19601)
    before = await inputs_of(db, team)

    async def replace():
        await commit_new_current_member(db, team, people[1], pid=19601, cwd="/same-workspace")
        assert await inputs_of(db, team) == before         # the native input tuple cannot see it

    summary, _elapsed = await summary_for(db, monkeypatch, people, team, attention=_HookedAttention(replace))
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"
    assert not [item for item in summary.attention if item.code == "unanswered_request"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_session_replaced_between_the_summarys_native_await_and_the_stall_view_is_not_old_evidence(db, monkeypatch):
    team, people = await bound_fixture(db, monkeypatch, pid=19602)
    before = await inputs_of(db, team)

    async def replace():
        await commit_new_session_same_member(db, team, people[1], pid=19602, cwd="/same-workspace")
        assert await inputs_of(db, team) == before

    summary, _elapsed = await summary_for(db, monkeypatch, people, team, attention=_HookedAttention(replace))
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.complete is False and view.reason == "fence_changed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [
    [ValueError("activity_context_limit"), OSError("read failed")],
    [TimeoutError("baseline capture timed out")],
], ids=["errors", "timeout"])
async def test_a_failed_early_summary_capture_is_untrusted_and_never_replaced(tmp_path, monkeypatch, failures):
    # Scenario: The summary's first native capture fails (ValueError, OSError) or times out.
    # The two injected errors enter the same first-capture handler and share this case; the timeout is its own case.
    # Each injection runs on its own database and patches (was 3 parametrized cases).
    case = _case_a_failed_early_summary_capture_is_untrusted_and_never_replaced
    for n, failure in enumerate(failures):
        async with fresh_db(tmp_path / f"v{n}") as db:
            with monkeypatch.context() as mp:
                try:
                    await case(db, mp, failure)
                except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                    error.add_note(f"case: {case.__name__}, failure: {failure!r}")
                    raise


async def _case_a_failed_early_summary_capture_is_untrusted_and_never_replaced(db, monkeypatch, failure):
    from app.services import agent_team_summary_service as summary_module
    from app.services.mail_request_stall_service import mail_request_stall_service

    team, people = await bound_fixture(db, monkeypatch, pid=19603)
    monkeypatch.setattr(summary_module, "asyncio", _freeze_failed_capture_clock(monkeypatch))
    original, calls = mail_request_stall_service._coherent_snapshot, []

    async def failing(*args):
        calls.append(1)
        if len(calls) == 1:
            raise failure
        return await original(*args)

    monkeypatch.setattr(mail_request_stall_service, "_coherent_snapshot", failing)
    seen = []
    observe_original = mail_request_stall_service.observe

    async def spy(*args, **kwargs):
        seen.append(kwargs.get("native_baseline", "omitted"))
        return await observe_original(*args, **kwargs)

    monkeypatch.setattr(mail_request_stall_service, "observe", spy)
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)
    view = summary.supervisor_observation.unanswered_requests
    assert seen == [None]                          # a FAILED capture is passed as None, not as omitted
    assert len(calls) == 1                         # no replacement baseline was ever taken
    assert view.items == [] and view.complete is False
    assert view.reason == ("stall_timeout" if isinstance(failure, TimeoutError) else "native_unknown")
    assert not [item for item in summary.attention if item.code == "unanswered_request"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_summary_passes_the_baseline_it_captured_before_the_native_await(db, monkeypatch):
    from app.services.mail_request_stall_service import _UNSET, mail_request_stall_service

    team, people = await bound_fixture(db, monkeypatch, pid=19604)
    slot_id = people[1].slot.id
    seen = []
    original = mail_request_stall_service.observe

    async def spy(*args, **kwargs):
        seen.append(kwargs.get("native_baseline", _UNSET))
        return await original(*args, **kwargs)

    monkeypatch.setattr(mail_request_stall_service, "observe", spy)
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)
    assert len(seen) == 1 and seen[0] is not _UNSET and seen[0] is not None
    inputs, identity = seen[0]
    assert slot_id in identity


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_failed_early_capture_leaves_the_summarys_other_data_in_place(db, monkeypatch):
    from app.services.mail_request_stall_service import mail_request_stall_service

    team, people = await bound_fixture(db, monkeypatch, pid=19605)

    async def failing(*args):
        raise OSError("read failed")

    monkeypatch.setattr(mail_request_stall_service, "_coherent_snapshot", failing)
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)
    assert summary is not None
    incomplete = [item for item in summary.attention if item.code == "unanswered_request_incomplete"]
    assert len(incomplete) == 1 and incomplete[0].coverage_reason == "native_unknown"
    assert summary.supervisor_observation.unanswered_requests.reason == "native_unknown"


# --- the reply proof descends the request's own thread through an index (F4, revision D) -------------

async def reply_chain(db, request, people, depth, *, bottom=None, keyed=False):
    """``depth`` replies by the requester, each under the previous one, then optionally a reply by ``bottom``."""
    parent = request.id
    for _ in range(depth):
        parent = (await add_reply(db, people[0], parent)).id
    if bottom is None:
        return parent
    row = MailMessage(kind="answer" if keyed else "message", sender_member_id=bottom.id, thread_root_id=parent,
                      payload={"resolves_request_id": 999} if keyed else None, body_markdown="reply",
                      audience_type="member", audience_id=str(bottom.id))
    db.add(row)
    await db.flush()
    return row


def candidate_of(request, person):
    return SimpleNamespace(id=request.id, recipient_member_id=person.id)


@sqlite_only
@pytest.mark.asyncio
async def test_unrelated_rows_never_cost_the_proof(tmp_path):
    # Scenario: 200 unrelated replies spend no row budget; the proof's VM work does not grow from 600 to 6,000
    # unrelated rows; the reply probe searches the thread-root index without sorting; each on a database of its own
    # (was test_the_proof_does_not_spend_the_row_budget_on_unrelated_replies,
    # test_the_proof_work_does_not_grow_with_unrelated_rows and
    # test_the_reply_probe_uses_the_thread_root_index_without_sorting).
    async with fresh_db(tmp_path / "row-budget") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        unrelated = await add_reply(db, people[2], None)
        await db.flush()
        for _ in range(200):
            await add_reply(db, people[1], unrelated.id)
        await db.commit()
        cleared, proven, used = await MailRequestStallService()._legacy_reply_clears(
            db, candidate_of(request, people[1]), 256, {}, [0])
        assert (cleared, proven) == (False, True) and used <= 2
    async with fresh_db(tmp_path / "vm-work") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        other = await add_reply(db, people[2], None)
        await db.flush()
        service = MailRequestStallService()
        candidate = candidate_of(request, people[1])
        await _bulk_unrelated(db, other.id, people[2], 600)
        small = await _vm_operations(db, lambda: service._legacy_reply_clears(db, candidate, 256, {}, [0]))
        await _bulk_unrelated(db, other.id, people[2], 5400)
        large = await _vm_operations(db, lambda: service._legacy_reply_clears(db, candidate, 256, {}, [0]))
        assert large <= small * 1.25 + 200, (small, large)
    async with fresh_db(tmp_path / "index") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.commit()
        query = MailRequestStallService._reply_probe(request.id, request.id, 33)
        sql = str(query.compile(db.bind, compile_kwargs={"literal_binds": True}))
        detail = " ".join(row[3] for row in (await db.execute(text("EXPLAIN QUERY PLAN " + sql))).all())
        assert "SEARCH" in detail and "ix_mail_messages_thread_root_id" in detail
        assert "TEMP B-TREE" not in detail and "SCAN" not in detail


async def _bulk_unrelated(db, parent, sender, count):
    rows = [{"kind": "message", "sender_member_id": sender.id, "thread_root_id": parent, "body_markdown": "r",
             "audience_type": "member", "audience_id": str(sender.id)} for _ in range(count)]
    await db.execute(MailMessage.__table__.insert(), rows)
    await db.commit()


async def _vm_operations(db, read):
    connection = await (await db.connection()).get_raw_connection()
    driver, ticks = connection.driver_connection, [0]

    def tick():
        ticks[0] += 1
        return 0

    await driver.set_progress_handler(tick, 10)
    try:
        await read()
    finally:
        await driver.set_progress_handler(None, 0)
    return ticks[0] * 10


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_descent_deeper_than_the_hop_bound_is_unproven(db):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.flush()
    await reply_chain(db, request, people, 34, bottom=people[1])
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.items == [] and view.reason == "reply_scan_limit" and not view.complete


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_probe_never_exceeds_its_row_or_read_capacity(tmp_path):
    # Scenario: a probe limited by the remaining row capacity, then reads charged one per probe up to the last read,
    # each on a database of its own (was test_a_probe_never_reads_past_the_remaining_row_capacity and
    # test_every_probe_is_charged_one_read_and_the_last_read_is_the_last).
    async with fresh_db(tmp_path / "row-capacity") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        for _ in range(10):
            await add_reply(db, people[0], request.id)
        await db.commit()
        service = MailRequestStallService()
        limits = []
        original = MailRequestStallService._reply_probe

        def spy(parent, request_id, limit):
            limits.append(limit)
            return original(parent, request_id, limit)

        service._reply_probe = spy
        result = await service._legacy_reply_clears(db, candidate_of(request, people[1]), 5, {}, [0])
        assert result == (False, False, 5) and limits == [5]        # capacity 5: limit 5, five rows charged, unproven
        limits.clear()
        result = await service._legacy_reply_clears(db, candidate_of(request, people[1]), 256, {}, [512])
        assert result == (False, False, 0) and limits == []         # no read capacity: fail closed BEFORE any query
    async with fresh_db(tmp_path / "read-capacity") as db:
        team, people = await make_team(db)
        request = await add_request(db, people[0], people[1])
        await db.flush()
        await reply_chain(db, request, people, 3)
        await db.commit()
        counter = [510]
        result = await MailRequestStallService()._legacy_reply_clears(
            db, candidate_of(request, people[1]), 256, {}, counter)
        assert result == (False, False, 2) and counter[0] == 512      # reads 511 and 512 ran; a third is refused


# --- paging past requests that are provably answered (F4, revision E) --------------------------------

async def answered_roots(db, people, count, *, depth=1, first_age=THRESHOLD + 20000):
    """``count`` old roots to people[1], each answered only through a legacy nested reply (oldest first)."""
    roots = []
    for index in range(count):
        root = await add_request(db, people[0], people[1], age=first_age - index)
        await db.flush()
        await reply_chain(db, root, people, depth, bottom=people[1])
        roots.append(root)
    return roots


def record_cost(service):
    """Reads (examinations and probes, as the shared counter holds them) and rows spent by the proofs."""
    spent = {"reads": 0, "rows": 0}
    original = service._legacy_reply_clears

    async def wrapped(db_, candidate, rows_left, cache, counter):
        result = await original(db_, candidate, rows_left, cache, counter)
        spent["reads"] = counter[0]
        spent["rows"] += result[2]
        return result

    service._legacy_reply_clears = wrapped
    return spent


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_listing_is_complete_exactly_while_the_shared_cost_fits(tmp_path, monkeypatch):
    # Scenario: 64 and 100 answered roots, then 127, the most whose rows still fit the shared budget (2 x 127 = 254 of
    # 256); each count on its own database and patches (was 3 parametrized cases). The 64 case also covers the former
    # test_legacy_cleared_rows_still_do_not_hide_new_request, whose setup and assertion it contains.
    case = _case_the_listing_is_complete_exactly_while_the_shared_cost_fits
    for n, (answered, named) in enumerate([(64, "64"), (100, "100"), (127, "127, the budget boundary")]):
        async with fresh_db(tmp_path / f"v{n}") as db:
            with monkeypatch.context():
                try:
                    await case(db, answered)
                except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                    error.add_note(f"case: {case.__name__}, answered: {named}")
                    raise


async def _case_the_listing_is_complete_exactly_while_the_shared_cost_fits(db, answered):
    team, people = await make_team(db)
    await answered_roots(db, people, answered)
    newer = await add_request(db, people[0], people[1], age=THRESHOLD + 1)
    await db.commit()
    service = MailRequestStallService()
    spent = record_cost(service)
    view = await observe(db, team, states(people), service=service)
    assert spent == {"reads": 3 * answered + 2, "rows": 2 * answered}          # the cost model, as measured
    assert ids(view) == [newer.id] and view.complete is True and view.reason is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_history_beyond_the_row_budget_is_incomplete_and_the_newer_request_is_not_claimed(db):
    team, people = await make_team(db)
    await answered_roots(db, people, 128)                 # 256 rows: the whole row budget
    await add_request(db, people[0], people[1], age=THRESHOLD + 1)
    await db.commit()
    service = MailRequestStallService()
    spent = record_cost(service)
    view = await observe(db, team, states(people), service=service)
    assert spent["rows"] == 256 and spent["reads"] == 3 * 128 + 1     # its probe is refused before any query
    assert view.items == [] and view.complete is False and view.reason == "reply_scan_limit"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("answered,complete", [(12, True), (13, False)])
async def test_deep_legacy_chains_are_paged_past_until_the_row_budget_is_spent(db, answered, complete):
    team, people = await make_team(db)
    await answered_roots(db, people, answered, depth=20)             # 21 probes and 21 rows per root
    newer = await add_request(db, people[0], people[1], age=THRESHOLD + 1)
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.complete is complete
    assert (ids(view) == [newer.id] and view.reason is None) if complete else (
        view.items == [] and view.reason == "reply_scan_limit")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_candidates_that_do_not_qualify_keep_their_reasons_after_answered_ones(db):
    team, people = await make_team(db)
    await answered_roots(db, people, 70)
    await add_request(db, people[0], people[2], age=THRESHOLD + 5)      # addressee stopped
    await add_request(db, people[0], people[1], age=10)                 # too young
    await db.commit()
    view = await observe(db, team, states(people, p2="stopped"))
    assert view.items == [] and view.complete is False and view.reason == "native_unknown"
    quiet = await observe(db, team, states(people))
    assert [quiet.complete, quiet.reason] == [True, None]               # the same view with the addressee idle


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_every_examined_candidate_is_charged_a_read_even_when_it_does_not_qualify(db, monkeypatch):
    from app.services import mail_request_stall_service as module

    monkeypatch.setattr(module, "ANCESTRY_READ_BUDGET", 5)
    team, people = await make_team(db)
    for index in range(10):
        await add_request(db, people[0], people[1], age=10 + index)     # too young: no proof, still examined
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.items == [] and view.complete is False and view.reason == "candidate_limit"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_exhausted_read_budget_with_candidates_unexamined_is_never_complete(db, monkeypatch):
    from app.services import mail_request_stall_service as module

    monkeypatch.setattr(module, "ANCESTRY_READ_BUDGET", 10)
    team, people = await make_team(db)
    await answered_roots(db, people, 8)
    await add_request(db, people[0], people[1], age=THRESHOLD + 1)
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.items == [] and view.complete is False and view.reason == "candidate_limit"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_answered_candidate_is_never_the_sentinel_but_an_unanswered_one_is(db):
    team, people = await make_team(db)
    for index in range(64):
        await add_request(db, people[0], people[2], age=THRESHOLD + 10000 + index)   # working: unresolved
    await answered_roots(db, people, 1, first_age=THRESHOLD + 5)                      # the 65th: answered
    await db.commit()
    view = await observe(db, team, states(people, p2="working"))
    assert [view.complete, view.reason, view.items] == [True, None, []]
    await add_request(db, people[0], people[1], age=THRESHOLD + 1)                    # now a 66th, unanswered
    await db.commit()
    again = await observe(db, team, states(people, p2="working"))
    assert again.complete is False and again.reason == "candidate_limit"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_exactly_the_first_sixty_four_unresolved_candidates_are_evaluated(db):
    team, people = await make_team(db)
    await answered_roots(db, people, 5)
    for index in range(66):
        await add_request(db, people[0], people[1], age=THRESHOLD + 1000 - index)
    await db.commit()
    view = await observe(db, team, states(people))
    assert view.reason == "candidate_limit" and not view.complete
    assert len(view.items) == 16 and view.omitted_count == 64 - 16        # the 65th and 66th were not evaluated


async def candidate_pages(service):
    pages = []
    original = service._candidates

    async def spy(db_, preset_id, *args, **kwargs):
        rows, more = await original(db_, preset_id, *args, **kwargs)
        pages.append([row.id for row in rows])
        return rows, more

    service._candidates = spy
    return pages


@pytest.mark.asyncio
async def test_pages_follow_one_keyset_cursor_and_no_candidate_is_examined_twice(db):
    team, people = await make_team(db)
    roots = await answered_roots(db, people, 70)
    newer = await add_request(db, people[0], people[1], age=THRESHOLD + 1)
    await db.commit()
    service = MailRequestStallService()
    pages = await candidate_pages(service)
    view = await observe(db, team, states(people), service=service)
    flat = [request_id for page in pages for request_id in page]
    assert [len(page) for page in pages] == [65, 6]
    assert flat == [root.id for root in roots] + [newer.id]               # oldest first, each exactly once
    assert ids(view) == [newer.id] and view.complete is True


@pytest.mark.asyncio
async def test_rows_that_share_a_timestamp_across_a_page_boundary_are_neither_skipped_nor_repeated(db):
    team, people = await make_team(db)
    stamp = datetime.utcnow()
    roots = []
    for _ in range(70):
        root = await add_request(db, people[0], people[1], age=THRESHOLD + 50, base=stamp)
        await db.flush()
        await reply_chain(db, root, people, 1, bottom=people[1])
        roots.append(root)
    newer = await add_request(db, people[0], people[1], age=THRESHOLD + 50, base=stamp)
    await db.commit()
    service = MailRequestStallService()
    pages = await candidate_pages(service)
    view = await observe(db, team, states(people), service=service)
    assert [request_id for page in pages for request_id in page] == [root.id for root in roots] + [newer.id]
    assert ids(view) == [newer.id] and view.complete is True


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_page_size_never_changes_the_view(tmp_path, monkeypatch):
    # Scenario: page sizes 1 (the minimum), 2 and 3, then 65 (one past the 64-candidate window); each on its own
    # database and patches (was 4 parametrized cases).
    case = _case_the_page_size_never_changes_the_view
    for n, (page, named) in enumerate([(1, "1, the minimum"), (2, "2"), (3, "3"), (65, "65, past the window")]):
        async with fresh_db(tmp_path / f"v{n}") as db:
            with monkeypatch.context() as mp:
                try:
                    await case(db, mp, page)
                except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                    error.add_note(f"case: {case.__name__}, page: {named}")
                    raise


async def _case_the_page_size_never_changes_the_view(db, monkeypatch, page):
    from app.services import mail_request_stall_service as module

    team, people = await make_team(db)
    await answered_roots(db, people, 4)
    first = await add_request(db, people[0], people[1], age=THRESHOLD + 90)
    await add_request(db, people[0], people[2], age=THRESHOLD + 80)      # stopped addressee: a reason
    await add_request(db, people[0], people[1], age=10)                  # too young
    last = await add_request(db, people[0], people[1], age=THRESHOLD + 5)
    await db.commit()
    expected = await observe(db, team, states(people, p2="stopped"))
    monkeypatch.setattr(module, "CANDIDATE_PAGE", page)
    view = await observe(db, team, states(people, p2="stopped"))
    assert ids(expected) == [first.id, last.id] and expected.reason == "native_unknown"
    assert (ids(view), view.complete, view.reason) == (ids(expected), expected.complete, expected.reason)


# --- privacy, order, repetition ---------------------------------------------------------------

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_external_requester_name_is_sanitized_and_nothing_private_is_exposed(db):
    team, people = await make_team(db)
    actor = MailExternalActor(actor_key="stall-actor", display_name="Ops token=SECRETVALUE123 " + "x" * 200,
                              kind="external_tool", token_hash=hashlib.sha256(b"t").hexdigest())
    db.add(actor)
    await db.flush()
    await add_request(db, None, people[1], actor=actor)
    await db.commit()
    view = await observe(db, team, states(people))
    dumped = view.model_dump_json()
    assert len(view.items) == 1 and len(view.items[0].requester) <= 80
    for forbidden in ("SECRETVALUE123", "PRIVATE-SUBJECT", "PRIVATE-BODY", "token_hash", "private"):
        assert forbidden not in dumped


@pytest.mark.asyncio
async def test_order_is_deterministic_and_repeated_observations_are_identical(db):
    team, people = await make_team(db)
    newer = await add_request(db, people[0], people[1], age=THRESHOLD + 10)
    older = await add_request(db, people[2], people[1], age=THRESHOLD + 500)
    same_age_first = await add_request(db, people[0], people[2], age=THRESHOLD + 200)
    await db.commit()
    first = await observe(db, team, states(people))
    second = await observe(db, team, states(people))
    assert ids(first) == [older.id, same_age_first.id, newer.id]
    assert [item.model_dump(exclude={"unanswered_seconds"}) for item in first.items] == [
        item.model_dump(exclude={"unanswered_seconds"}) for item in second.items]
    assert first.items[0].text == f"{people[1].name} has not answered {people[2].name}'s request for {(THRESHOLD + 500) // 60} min."


# --- the real summary and the authenticated check-in ------------------------------------------

def fake_native(monkeypatch, people, by_index=None, boom=False, before_observation=None):
    by_index = by_index or {}
    owners = [(person.slot.id, person.id) for person in people]     # plain ids: ORM rows expire later

    async def observe_team(db, preset_id, **kwargs):
        if before_observation is not None:
            await before_observation()
        else:
            await asyncio.sleep(0)
        if kwargs.get("input_fence") is not None:
            kwargs["input_fence"].clear()
        return SimpleNamespace(
            slots=[SimpleNamespace(slot_id=person.slot.id, state=by_index.get(index, "idle"), waiting_input=None)
                   for index, person in enumerate(people)],
            valid_until=datetime.now(timezone.utc) + timedelta(seconds=60))

    async def team_inputs(db, preset_id, max_rows=None, identity=None):
        if identity is not None:
            for slot_id, member_id in owners:
                identity[slot_id] = (member_id, ())
        return []

    monkeypatch.setattr("app.services.agent_activity_service.observe_team", observe_team)
    monkeypatch.setattr("app.services.agent_activity_service._team_inputs", team_inputs)
    if boom:
        # Only this signal's own native read fails; the unrelated team_idle projection is untouched.
        async def failing(self, db, preset_id):
            raise OSError("native read failed")

        monkeypatch.setattr(MailRequestStallService, "_native_states", failing)


class _Attention:
    async def summary(self, db, preset_id):
        return {"coverage_complete": True, "actions": [],
                "observation_expires_at": datetime.now(timezone.utc) + timedelta(seconds=60)}

    async def dispatch_snapshot(self, db, scopes):
        return {"complete": True, "actions": []}


class _HookedAttention(_Attention):
    """The summary calls dispatch_snapshot after its native await and before the stall view starts."""

    def __init__(self, action):
        self.action = action

    async def dispatch_snapshot(self, db, scopes):
        await self.action()
        return await super().dispatch_snapshot(db, scopes)


@pytest.mark.asyncio
async def test_the_team_summary_shows_the_request_on_both_surfaces(db, monkeypatch):
    from app.services.agent_team_summary_service import AgentTeamSummaryService

    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: None)
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.commit()
    fake_native(monkeypatch, people)
    summary = await AgentTeamSummaryService(attention=_Attention()).summary(db, team.id)
    entries = [item for item in summary.attention if item.code == "unanswered_request"]
    assert [entry.request_id for entry in entries] == [request.id]
    assert entries[0].requester == people[0].name and entries[0].recipient == people[1].name
    assert entries[0].unanswered_seconds >= THRESHOLD
    assert not [item for item in summary.attention if item.code == "unanswered_request_incomplete"]
    view = summary.supervisor_observation.unanswered_requests
    assert [item.request_id for item in view.items] == [request.id] and view.complete is True
    # team_idle and next-actor authority are untouched by this signal.
    assert not [item for item in summary.attention if item.code == "team_idle"]
    assert summary.next_actors == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_team_summary_labels_an_incomplete_view_with_its_reason(db, monkeypatch):
    from app.services.agent_team_summary_service import AgentTeamSummaryService

    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: None)
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    fake_native(monkeypatch, people, {1: "unknown"})
    summary = await AgentTeamSummaryService(attention=_Attention()).summary(db, team.id)
    incomplete = [item for item in summary.attention if item.code == "unanswered_request_incomplete"]
    assert len(incomplete) == 1 and incomplete[0].coverage_reason == "native_unknown"
    assert not [item for item in summary.attention if item.code == "unanswered_request"]
    assert summary.supervisor_observation.unanswered_requests.complete is False


async def summary_for(db, monkeypatch, people, team, attention=None, **service_args):
    from app.services.agent_team_summary_service import AgentTeamSummaryService

    monkeypatch.setattr("app.services.agent_team_summary_service.hold_code", lambda: None)
    started = asyncio.get_running_loop().time()
    summary = await AgentTeamSummaryService(attention=attention or _Attention(), **service_args).summary(
        db, team.id)
    return summary, asyncio.get_running_loop().time() - started


def slow_stall_mail_phase(monkeypatch, clock, seconds):
    from app.services.mail_request_stall_service import mail_request_stall_service

    original = mail_request_stall_service._observe

    async def slow(*args):
        clock.now += seconds
        return await original(*args)

    monkeypatch.setattr(mail_request_stall_service, "_observe", slow)
    return mail_request_stall_service


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_summary_keeps_the_five_second_stall_budget_inside_its_eight_second_window(db, monkeypatch, stall_clock):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    async def advance_native():
        stall_clock.now += 0.1875

    fake_native(monkeypatch, people, before_observation=advance_native)
    stall = slow_stall_mail_phase(monkeypatch, stall_clock, 0.1875)
    monkeypatch.setattr(stall, "deadline_seconds", 0.25)
    summary, _elapsed = await summary_for(db, monkeypatch, people, team)    # the default eight-second window
    # The summary's own window is not exceeded, so it completes; the stall view is bounded by its own budget.
    assert stall_clock.now == 100.375
    assert summary.coverage_complete is True
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.reason == "stall_timeout" and view.complete is False
    assert not [item for item in summary.attention if item.code == "unanswered_request"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_unrelated_summary_reads_do_not_spend_the_stall_budget(db, monkeypatch, stall_clock):
    from app.services.mail_request_stall_service import mail_request_stall_service

    class SlowHumanActions(_Attention):
        async def summary(self, db, preset_id):
            stall_clock.now += 0.5  # More than the entire stall budget.
            return await super().summary(db, preset_id)

    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1], age=THRESHOLD + 60)
    await db.commit()
    request_id = request.id
    fake_native(monkeypatch, people)
    monkeypatch.setattr(mail_request_stall_service, "deadline_seconds", 0.25)
    summary, _ = await summary_for(db, monkeypatch, people, team, attention=SlowHumanActions())
    assert stall_clock.now == 100.5
    assert summary.coverage_complete
    view = summary.supervisor_observation.unanswered_requests
    assert view.complete and ids(view) == [request_id]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_summary_native_await_itself_stops_at_the_stall_budget(db, monkeypatch):
    from app.services import agent_activity_service as activity_module
    from app.services import agent_team_summary_service as summary_module
    from app.services import mail_request_stall_service as stall_module

    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    fake_native(monkeypatch, people, before_observation=asyncio.Event().wait)
    run_native_observation = activity_module.observe_team
    native_observation = None
    native_timeouts = []

    def observe_native(*args, **kwargs):
        nonlocal native_observation
        native_observation = run_native_observation(*args, **kwargs)
        return native_observation

    async def wait_for_native_only(awaitable, *, timeout):
        if awaitable is native_observation:
            native_timeouts.append(timeout)
            return await asyncio.wait_for(awaitable, timeout=timeout)
        return await awaitable

    # Keep real cancellation on the native await and exclude unrelated database latency.
    loop = SimpleNamespace(time=lambda: 100.0)
    virtual_asyncio = SimpleNamespace(get_running_loop=lambda: loop, wait_for=wait_for_native_only)
    monkeypatch.setattr(activity_module, "observe_team", observe_native)
    monkeypatch.setattr(summary_module, "asyncio", virtual_asyncio)
    monkeypatch.setattr(stall_module, "asyncio", virtual_asyncio)
    monkeypatch.setattr(stall_module.mail_request_stall_service, "deadline_seconds", 0.2)
    summary, _ = await summary_for(db, monkeypatch, people, team)
    assert native_timeouts == pytest.approx([0.2])
    assert summary.coverage_complete is False
    assert any(reason.code == "observation_timeout" and reason.source == "native" for reason in summary.coverage_reason)
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.reason == "stall_timeout" and view.complete is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_earlier_summary_deadline_caps_the_stall_observation(db, monkeypatch, stall_clock):
    from app.services import mail_request_stall_service as stall_module

    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    fake_native(monkeypatch, people)

    stall = stall_module.mail_request_stall_service
    monkeypatch.setattr(stall, "deadline_seconds", 5.0)
    observation_seconds = 0.5
    summary_deadline = stall_clock.now + observation_seconds
    capture_baseline, observe_stalls = stall.capture_baseline, stall.observe

    async def capture_capped_baseline(db, preset_id, deadline):
        assert deadline == summary_deadline
        return await capture_baseline(db, preset_id, deadline)

    class SlowAttention(_Attention):
        async def summary(self, *args, **kwargs):
            # Time spent outside the stall observation must still count against the summary deadline.
            stall_clock.now += 0.125
            return await super().summary(*args, **kwargs)

    async def observe_after_delay(*args, deadline, **kwargs):
        assert deadline == summary_deadline
        stall_clock.now += 2.0
        return await observe_stalls(*args, deadline=deadline, **kwargs)

    monkeypatch.setattr(stall, "capture_baseline", capture_capped_baseline)
    monkeypatch.setattr(stall, "observe", observe_after_delay)
    summary, _ = await summary_for(db, monkeypatch, people, team, attention=SlowAttention(),
                                   observation_seconds=observation_seconds)
    view = summary.supervisor_observation.unanswered_requests
    assert view.items == [] and view.complete is False and view.reason == "stall_timeout"


@pytest_asyncio.fixture
async def supervisor_client(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_token", "synthetic-director-token")

    async def database():
        yield db

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = database
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous


async def bound_supervisor(db, supervisor_client, team):
    actor = MailExternalActor(actor_key="stall-supervisor", display_name="Supervisor", kind="external_tool",
                              token_hash=hashlib.sha256(b"synthetic-actor-token").hexdigest())
    db.add(actor)
    await db.commit()
    await supervisor_client.put(f"/api/v1/agent-teams/presets/{team.id}/supervisor", json={"actor_id": actor.id},
                                headers={"X-Synth-City-Operator-Token": "synthetic-director-token"})
    return {"Authorization": "Bearer synthetic-actor-token"}


def checkin_payload():
    return {"next_check_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_authenticated_checkin_returns_the_view_next_to_an_unchanged_team_idle(db, supervisor_client, monkeypatch):
    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    await db.commit()
    auth = await bound_supervisor(db, supervisor_client, team)
    fake_native(monkeypatch, people)
    response = await supervisor_client.post("/api/v1/external/agent-mail/supervisor-checkin",
                                            json={**checkin_payload(), "preset_id": team.id}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "healthy" and body["team_idle"] == []
    assert [item["request_id"] for item in body["unanswered_requests"]["items"]] == [request.id]
    assert body["unanswered_requests"]["complete"] is True
    assert "PRIVATE-BODY" not in response.text and "PRIVATE-SUBJECT" not in response.text
    assert db.bind.pool.checkedout() <= 1                 # the reads gave their connections and transactions back


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_checkin_promise_is_committed_and_returned_when_the_observation_fails(db, supervisor_client, monkeypatch):
    team, people = await make_team(db)
    await add_request(db, people[0], people[1])
    await db.commit()
    auth = await bound_supervisor(db, supervisor_client, team)
    fake_native(monkeypatch, people, boom=True)
    response = await supervisor_client.post("/api/v1/external/agent-mail/supervisor-checkin",
                                            json={**checkin_payload(), "preset_id": team.id}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "healthy"
    assert body["unanswered_requests"]["complete"] is False
    assert body["unanswered_requests"]["reason"] == "native_unknown"
    assert body["unanswered_requests"]["items"] == []
    await db.refresh(team)
    assert team.supervisor_next_check_at is not None


# One statement under each handler of the two observations: its text, and which of the statements with it.
NATIVE, UPDATE_PROGRESS = "SELECT 'native'", "UPDATE github_team_progress"
SNAPSHOT = "transaction_isolation" if POSTGRES else "data_version"
HANDLERS = {
    "idle-read": [(NATIVE, 1)], "idle-clean-up": [(NATIVE, 1), (UPDATE_PROGRESS, 1)], "idle-store": [(UPDATE_PROGRESS, 1)],
    "requests-baseline": [(SNAPSHOT, 1)], "requests-native": [(NATIVE, 2)], "requests-view": [("AS recipient_name", 1)]}


def lose():
    """PostgreSQL ends the connection. SQLite has none to lose, so the test raises what SQLAlchemy raises then."""
    if POSTGRES:
        return "SELECT pg_terminate_backend(pg_backend_pid())", ()
    raise DBAPIError("SELECT", (), Exception("connection was closed"), connection_invalidated=True)


def ask_wrongly():
    if POSTGRES:
        return "SELECT missing_column", ()
    raise ProgrammingError("SELECT", (), Exception("missing column"))  # aiosqlite has OperationalError for this


def busy():
    raise OperationalError("SELECT", (), Exception("database is locked"))


def refuse_connection():
    raise ConnectionRefusedError


def written_by_another_poll():
    raise IntegrityError("INSERT", (), Exception("duplicate key"))


@pytest_asyncio.fixture
async def checkin(db, supervisor_client, monkeypatch):
    """A check-in in which the listed statements fail; its answer, the saved promise and the saved progress."""
    from app.services import agent_activity_service

    team, people = await make_team(db)
    request = await add_request(db, people[0], people[1])
    db.add(GithubTeamProgress(preset_id=team.id, fingerprint="before", last_progress_at=datetime(2026, 1, 1), items={}))
    await db.commit()
    auth = await bound_supervisor(db, supervisor_client, team)
    fake_native(monkeypatch, people)
    observe, failures, seen = agent_activity_service.observe_team, {}, {}

    async def observe_team(session, *args, **kwargs):
        await session.execute(text(NATIVE))
        return await observe(session, *args, **kwargs)

    def before_statement(_connection, _cursor, statement, parameters, _context, _many):
        named = f"last {statement}" if "progress" in seen else statement
        if "FROM github_team_progress" in statement:    # the reads after this one decide about an idle team
            seen["progress"] = 1
        for part in {part for part, _number in failures if part in named}:
            seen[part] = seen.get(part, 0) + 1
            if (part, seen[part]) in failures:
                return failures.pop((part, seen[part]))()
        return statement, parameters

    monkeypatch.setattr(agent_activity_service, "observe_team", observe_team)
    event.listen(db.bind.sync_engine, "before_cursor_execute", before_statement, retval=True)

    async def run(failing):
        failures.update(failing)
        seen.clear()
        promise = checkin_payload()
        try:
            response = await supervisor_client.post("/api/v1/external/agent-mail/supervisor-checkin",
                                                    json={**promise, "preset_id": team.id}, headers=auth)
        finally:
            assert not failures                       # each listed statement ran
            await db.refresh(team)
            assert team.supervisor_next_check_at.isoformat() == promise["next_check_at"].removesuffix("+00:00")
        assert response.status_code == 200, response.status_code
        progress = await db.scalar(select(GithubTeamProgress.fingerprint).execution_options(populate_existing=True))
        return response.json(), progress, request.id

    return run


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [lose, busy])
@pytest.mark.parametrize("handler", HANDLERS)
async def test_a_connection_lost_after_the_checkin_is_a_failed_read(checkin, handler, failure):
    body, progress, request_id = await checkin({statement: failure for statement in HANDLERS[handler]})
    view = body["unanswered_requests"]
    assert body["status"] == "healthy" and body["team_idle"] == []
    if handler.startswith("requests"):
        assert (view["complete"], view["reason"], view["items"]) == (False, "native_unknown", [])
    else:
        assert view["complete"] is True and [item["request_id"] for item in view["items"]] == [request_id]
    if handler.startswith("idle"):                    # unknown: no idle time is claimed from before the failure
        assert progress == ("unknown" if handler == "idle-read" else "before")


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("handler", HANDLERS)
async def test_a_wrong_query_after_the_checkin_is_still_raised(checkin, handler):
    *earlier, last = HANDLERS[handler]
    with pytest.raises(ProgrammingError):
        await checkin({**{statement: lose for statement in earlier}, last: ask_wrongly})


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [
    {(NATIVE, 1): lose, (UPDATE_PROGRESS, 1): refuse_connection},
    {(NATIVE, 1): lose, (UPDATE_PROGRESS, 1): written_by_another_poll},
    {(UPDATE_PROGRESS, 1): written_by_another_poll},
], ids=["no-new-connection", "clean-up-overtaken", "store-overtaken"])
async def test_the_checkin_answers_when_the_progress_is_not_saved(checkin, failures):
    body, progress, _ = await checkin(failures)
    assert body["team_idle"] == [] and progress == "before" and body["unanswered_requests"]["complete"] is True


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [lose, busy])
@pytest.mark.parametrize("last_read", ["last SELECT agent_team_presets", "last SELECT team_github_scopes"])
async def test_a_failed_last_read_ends_the_idle_interval(db, checkin, monkeypatch, last_read, failure):
    """Nothing changed for a long time, so a good check-in reports the item. The failed one leaves no old time."""
    monkeypatch.setattr("app.services.github_team_idle_service.hold_code", lambda: None)
    team = await db.scalar(select(AgentTeamPreset))
    team.autonomy_enabled = True
    scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="repo", repo_path="/fixture", enabled=True)
    db.add(scope)
    await db.flush()
    db.add(GithubWorkItem(scope_id=scope.id, issue_number=1, issue_title="Idle", issue_url="https://example.test/1",
                          github_updated_at=datetime.utcnow(), dispatch_status="dispatched", dispatch_nonce="attempt"))
    await db.commit()
    _, fingerprint, _ = await checkin({})
    old = datetime(2026, 1, 1)
    await db.execute(update(GithubTeamProgress).values(last_progress_at=old))
    await db.commit()
    assert [entry["issue_number"] for entry in (await checkin({}))[0]["team_idle"]] == [1]

    body, progress, _ = await checkin({(last_read, 1): failure})
    assert (body["team_idle"], progress) == ([], "unknown") and body["unanswered_requests"]["complete"] is True

    body, progress, _ = await checkin({})
    since = await db.scalar(select(GithubTeamProgress.last_progress_at).execution_options(populate_existing=True))
    assert (body["team_idle"], progress) == ([], fingerprint) and since > old
