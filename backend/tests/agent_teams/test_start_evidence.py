"""DP-D7b (#2695): the start of the factory finds out which existing items had started."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, null, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.database import Base, FactoryAuditEvent, GithubWorkItem, GithubWorkspace, MailMessage
from app.services import start_evidence
from app.services.start_evidence import NOTE, classify_start, read_start_evidence, record_existing_starts
from tests.agent_teams.test_github_dispatch_service import _lease_for, _pending_item, _team
from tests.upgrade.v461_fixture import build_v461_starts

pytestmark = pytest.mark.invariant

WITHOUT_START = {"never prepared", "stopped before the brief", "reused", "reused id",
                 "for v4.7", "for the limit", "for an unknown launch", "for a downgrade"}


@pytest.fixture(scope="module")
def starts(tmp_path_factory):
    return build_v461_starts(tmp_path_factory.mktemp("v461-starts"))


def _rows(path, table="github_work_items", key="id"):
    with closing(sqlite3.connect(path)) as database:
        database.row_factory = sqlite3.Row
        return {row[key]: dict(row) for row in database.execute(f"SELECT * FROM {table}")}


def _item(starts, path, name):
    return _rows(path)[starts.items[name]]


def _state(row):
    return row["dispatch_status"], row["escalation_reason"], row["dispatch_nonce"] is not None


def _leases(path):
    return {row["leased_item_id"]: (row["id"], row["leased_at"], row["lease_token"])
            for row in _rows(path, "github_workspaces").values() if row["leased_item_id"]}


@pytest.mark.parametrize("name", ["stopped before the brief", "never prepared"])
def test_stopped_before_the_brief_or_never_prepared_is_not_started(starts, name):
    assert _item(starts, starts.v461, name)["dispatch_attempt"] == 0
    before, after = _item(starts, starts.v461, name), _item(starts, starts.upgraded, name)
    added = ("first_brief_at", "unstarted_attempt", "dependency_hold", "dependency_checked_at", "review_round_state")
    assert after == {**before, **dict.fromkeys(added)}


def test_failed_mail_with_a_started_session_then_retry_is_started(starts):
    before, after = _item(starts, starts.v461, "spawned"), _item(starts, starts.upgraded, "spawned")
    assert (before["brief_message_id"], before["dispatch_nonce"], before["ack_received_at"]) == (None, None, None)
    launched = next(iter(_rows(starts.v461, "agent_team_launch_items", "launch_id").values()))
    assert launched["launch_id"] == before["launch_id"]
    assert after["first_brief_at"] == min(launched["created_at"], before["dispatched_at"])
    assert _state(after) == ("pending", None, False)  # a person retried it already, so it goes on


def test_reused_pane_without_mail_is_not_started(starts):
    assert _item(starts, starts.v461, "reused")["dispatch_attempt"] == 1
    assert _item(starts, starts.upgraded, "reused")["first_brief_at"] is None
    # The launch entry belongs to the second attempt. It says nothing about the first one.
    twice = _item(starts, starts.upgraded, "reused twice")
    assert twice["first_brief_at"] is not None and _state(twice) == ("pending", None, False)


@pytest.mark.parametrize("name", ["refused", "refused after a reuse"])
def test_prepared_without_a_result_is_escalated_and_keeps_its_lease(starts, name):
    """The first item also has Mail that names it but is not the factory's, next to Mail with a broken item id."""
    before, after = _item(starts, starts.v461, name), _item(starts, starts.upgraded, name)
    assert _state(before) == ("pending", None, True)
    assert _state(after) == ("escalated", "launch_outcome_unknown", True)
    assert (after["status_note"], after["pending_reason"]) == (NOTE, None)
    assert after["first_brief_at"] is not None and after["recovery_escalated_at"] is not None
    kept = ("owner_slot_id", "dispatch_nonce", "dispatch_attempt", "dispatch_head_ref", "launch_id")
    assert [after[field] for field in kept] == [before[field] for field in kept]
    assert _leases(starts.upgraded) == _leases(starts.v461) and before["id"] in _leases(starts.v461)
    events = [event for event in _rows(starts.upgraded, "factory_audit_events").values()
              if event["item_id"] == before["id"] and event["source"] == "database.init_db"]
    assert [(event["event_kind"], event["actor_kind"]) for event in events] == [("work_lifecycle", "system")]
    assert json.loads(events[0]["after_values"])["dispatch_status"] == "escalated"
    # Nobody is woken and no Mail is written: a command line also runs this start.
    assert _rows(starts.upgraded, "mail_messages") == _rows(starts.v461, "mail_messages")


def test_launch_that_stopped_is_uncertain_and_stays_with_its_builder(starts):
    """Nothing sends a `dispatched` item again. The existing check of an unread brief finds a silent builder."""
    before, after = (_item(starts, path, "stopped in the launch") for path in (starts.v461, starts.upgraded))
    assert after["first_brief_at"] is not None
    assert _state(after) == _state(before) == ("dispatched", None, True)


def test_failed_spawn_is_uncertain(starts):
    before, after = _item(starts, starts.v461, "failed spawn"), _item(starts, starts.upgraded, "failed spawn")
    assert after["first_brief_at"] is not None and _state(after) == _state(before) == ("failed", None, True)


@pytest.mark.parametrize("name", ["mail only", "handed over", "delivered"])
def test_stored_mail_is_started(starts, name):
    mails = [mail for mail in _rows(starts.v461, "mail_messages").values()
             if json.loads(mail["payload"] or "{}").get("work_item_id") == starts.items[name]]
    after = _item(starts, starts.upgraded, name)
    assert after["first_brief_at"] <= mails[0]["created_at"] and _state(after) == ("dispatched", None, True)


def test_mail_of_a_deleted_item_with_the_same_id_does_not_count(starts):
    assert starts.items["reused id"] in {json.loads(mail["payload"] or "{}").get("work_item_id")
                                         for mail in _rows(starts.v461, "mail_messages").values()}
    assert _item(starts, starts.upgraded, "reused id")["first_brief_at"] is None


def test_second_start_changes_nothing(starts):
    assert {name for name, item in starts.items.items()
            if _rows(starts.upgraded)[item]["first_brief_at"] is None} == WITHOUT_START
    for table in ("github_work_items", "github_workspaces", "factory_audit_events", "mail_messages"):
        assert _rows(starts.again, table) == _rows(starts.upgraded, table)


def test_unstarted_item_of_v47_stays_unstarted(starts):
    before, after = (_item(starts, path, "for v4.7") for path in (starts.downgraded, starts.upgraded_again))
    assert before["unstarted_attempt"] == before["dispatch_attempt"] == 1
    assert _state(before) == ("pending", None, True)
    assert after == before


def test_retry_made_during_a_downgrade_is_found(starts):
    after = _item(starts, starts.upgraded_again, "for a downgrade")
    assert after["first_brief_at"] is not None and _state(after) == ("pending", None, False)
    # v4.7 prepared this attempt, but only v4.6.1 launches without a stored Mail.
    unknown = _item(starts, starts.upgraded_again, "for an unknown launch")
    assert unknown["unstarted_attempt"] == unknown["dispatch_attempt"] == 1
    assert unknown["first_brief_at"] is not None
    assert _state(unknown) == ("escalated", "launch_outcome_unknown", True)


def test_known_limit_of_a_downgrade(starts):
    """v4.6.1 went on with an attempt of v4.7: its Mail failed, and it stopped before it recorded the launch.

    No row shows that. The accepted answer of today is "not started", which is right for the brief.
    """
    before, after = (_item(starts, path, "for the limit") for path in (starts.downgraded, starts.upgraded_again))
    assert _state(before) == ("dispatched", None, True) and before["unstarted_attempt"] == 1
    assert after == before and after["first_brief_at"] is None


@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'factory.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as db:
        yield db, (await _team(db))[2]
    await engine.dispose()


@pytest.mark.asyncio
async def test_v461_database_gives_the_same_answers_before_the_upgrade(starts):
    engine = create_async_engine(f"sqlite+aiosqlite:///file:{starts.v461}?mode=ro&uri=true")
    async with AsyncSession(engine) as db:
        answers = {row.id: classify_start(row, evidence) for row, evidence in await read_start_evidence(db)}
    await engine.dispose()
    names = {name: answers[item] for name, item in starts.items.items()}
    assert {name for name, answer in names.items() if answer == "not_started"} == WITHOUT_START
    assert {name for name, answer in names.items() if answer == "started"} == {
        "spawned", "mail only", "handed over", "delivered"}
    assert "first_brief_at" not in _item(starts, starts.v461, "spawned")


def _row(**values):
    return SimpleNamespace(**{**dict.fromkeys((
        "brief_message_id", "ack_received_at", "pr_number", "escalation_reason", "launch_id", "dispatch_nonce",
        "unstarted_attempt")), "dispatch_status": "failed", "dispatch_attempt": 1, **values})


@pytest.mark.parametrize("launches, row, expected", [
    *[([(action, "x")], {}, "not_started") for action in ("reuse", "adopt", "blocked", "skip")],
    ([("other", "x")], {}, "uncertain"),
    ([("spawn", "blocked_provider_unavailable")], {}, "uncertain"),
    ([("spawn", "spawned")], {}, "started"),
    ([("reuse", "reused")], {"dispatch_status": "pending", "dispatch_nonce": "n"}, "uncertain"),
    ([("reuse", "reused")], {"dispatch_status": "pending"}, "not_started"),
    ([("spawn", "failed")], {"unstarted_attempt": 1}, "uncertain"),
    ([], {"unstarted_attempt": 1, "dispatch_attempt": 2}, "uncertain"),
    ([], {"dispatch_attempt": 0}, "not_started"),
    ([], {"dispatch_attempt": 0, "launch_id": 1}, "uncertain"),
    ([], {"dispatch_attempt": 0, "dispatch_nonce": "n"}, "uncertain"),  # prepared before attempts had a number
])
def test_order_of_the_rules(launches, row, expected):
    evidence = start_evidence.StartEvidence(launches=tuple(launches))
    assert classify_start(_row(**row), evidence) == expected


FACTS = {
    "assignment": (MailMessage, {}, "started"),
    "handoff": (MailMessage, {"kind": "github_dispatch_handoff"}, "started"),
    "other Mail": (MailMessage, {"kind": "github_dispatch_escalation"}, "not_started"),
    "old Mail": (MailMessage, {"sender_type": null()}, "started"),
    "old Mail of a member": (MailMessage, {"sender_type": null(), "sender_member_id": 1}, "not_started"),
    "old Mail of an actor": (MailMessage, {"sender_type": null(), "sender_actor_id": 1}, "not_started"),
    "Mail of a deleted member": (MailMessage, {"sender_type": "member"}, "not_started"),
    "contact": (GithubWorkspace, {"lease_last_owner_contact_at": datetime(2026, 1, 1)}, "started"),
    "lease": (GithubWorkspace, {}, "not_started"),
    "acknowledged": (GithubWorkItem, {"ack_received_at": datetime(2026, 1, 1)}, "started"),
    "Mail id": (GithubWorkItem, {"brief_message_id": 5}, "started"),
    "pull request": (GithubWorkItem, {"pr_number": 5}, "started"),
    "delivered pull request": (FactoryAuditEvent, {"artifact": "o/r/pull/5"}, "started"),
    "delivered document": (FactoryAuditEvent, {"artifact": "docs/design.md"}, "not_started"),
    "nothing": (GithubWorkItem, {}, "not_started"),
}


@pytest.mark.asyncio
async def test_each_fact_alone(factory):
    db, scope = factory
    items = {}
    for number, (fact, (table, values, _)) in enumerate(FACTS.items()):
        items[fact] = item = await _pending_item(db, scope, number)
        if table is MailMessage:
            payload = {"kind": values.get("kind", "github_dispatch_assignment"), "work_item_id": item.id}
            db.add(MailMessage(**{**values, "kind": "message", "body_markdown": "b", "payload": payload}))
        elif table is FactoryAuditEvent:
            db.add(FactoryAuditEvent(occurred_at=datetime.utcnow(), event_kind="delivery_evidence", source="s",
                                     actor_kind="scheduler", item_id=item.id, context_snapshot=values))
        elif table is GithubWorkspace:
            await _lease_for(db, scope, item, **values)
        for field, value in values.items() if table is GithubWorkItem else ():
            setattr(item, field, value)
    await db.commit()
    answers = {row.id: classify_start(row, evidence) for row, evidence in await read_start_evidence(db)}
    assert {fact: answers[item.id] for fact, item in items.items()} == {
        fact: expected for fact, (_, _, expected) in FACTS.items()}
    items["assignment"].dispatch_nonce = "n"  # it still waits, but its builder has the Mail: no person is needed
    await db.commit()
    await record_existing_starts(db)
    await db.refresh(items["assignment"])
    assert items["assignment"].first_brief_at is not None and items["assignment"].dispatch_status == "pending"


@pytest.mark.asyncio
async def test_no_value_of_a_payload_is_cast_to_a_number(factory):
    """SQLite accepts such a cast. PostgreSQL refuses "abc" and 10 ** 20, and the factory would not start."""
    db, _ = factory
    queries = []
    event.listen(db.bind.sync_engine, "before_execute", lambda _conn, clause, *_args: queries.append(clause))
    await read_start_evidence(db)
    compiled = [str(query.compile(dialect=postgresql.dialect())) for query in queries if hasattr(query, "compile")]
    mails = [query for query in compiled if "mail_messages.payload" in query]
    assert len(mails) == 1 and "AS INTEGER" not in mails[0]


@pytest.mark.asyncio
async def test_changed_row_is_left_alone(factory, monkeypatch):
    """Between the read and the write, the item is started, ended, retried or prepared again."""
    db, scope = factory
    items = [await _pending_item(db, scope, number) for number in range(4)]
    for item in items:
        item.dispatch_nonce, item.dispatch_attempt = f"n{item.id}", 1
    await db.commit()
    monkeypatch.setattr(start_evidence, "read_start_evidence", AsyncMock(return_value=await read_start_evidence(db)))
    items[0].first_brief_at = moment = datetime(2026, 1, 1)
    items[1].dispatch_status, items[2].dispatch_nonce, items[3].dispatch_attempt = "cancelled", None, 2
    await db.commit()
    await record_existing_starts(db)
    await db.commit()
    for item in items:
        await db.refresh(item)
    assert [(item.dispatch_status, item.first_brief_at) for item in items] == [
        ("pending", moment), ("cancelled", None), ("pending", None), ("pending", None)]
    assert (await db.scalars(select(FactoryAuditEvent))).all() == []
