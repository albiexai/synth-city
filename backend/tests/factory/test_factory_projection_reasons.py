"""#1181: no escalated or failed item projects "unknown". Every escalated or failed item maps to abandoned_by_operator or attempt_escalated; a reason the dispatcher
does not know is still never echoed.

#2709: what an item or an issue without one waits for, in the words of the reader who asks.
"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

import mcp_shim.agent_mail_server as shim
from app.api.v1 import read_authority
from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, DependencyDisplayDecision, GithubApprovalRequest,
    GithubAttemptScopeRevision, GithubRepositoryName, GithubWorkItem, MailMessage, TeamGithubScope,
)
from app.services import factory_projection_service as projection
from app.services import end_times, heavy_read_admission as admission_module, host_settings, shared_read_cache, work_dependencies
from app.services.dependency_projection import HIDDEN_TEXT
from app.services.dependency_rules import BaseTarget, HoldReason, to_json
from app.services.github_dispatch_service import (
    ESCALATION_REASONS, RESTORING_HOST_HOLDS_NOTE, github_dispatch_service,
)
from app.services.host_levels import Holds, host_levels
from app.services.host_memory import MEMORY_KEY
from app.services.issue_links_service import Blocker
from app.services.operations_health_service import operations_health_service
from app.services.supervisor_caller import SESSION_HEADER, SupervisorCaller
from tests.agent_teams.test_dependency_rules import NOT_PLANNED, OPEN, issue, judge
from tests.auth_clients import admin, agent, anonymous, emergency_key, gated_app, member
from tests.factory.test_dependency_projection import REASONS
from tests.factory.test_work_campaign_count import END, START, add, campaign_team, change, numbers, page, read, work

PRIVATE = "synthetic-private-reason-1181"


def _code(status, reason):
    item = SimpleNamespace(dispatch_status=status, escalation_reason=reason, ack_received_at=None)
    legacy = SimpleNamespace(pending_approval_status=None)
    result = projection.waiting(item, legacy, None)
    assert result.actor == "operator"
    assert PRIVATE not in result.model_dump_json()
    return result.reason_code


def test_every_dispatcher_reason_projects_attempt_escalated():
    for status in ("escalated", "failed"):
        for reason in sorted(ESCALATION_REASONS - {"abandoned_by_operator"}):
            assert _code(status, reason) == "attempt_escalated"


def test_an_operator_stop_keeps_its_own_code():
    for status in ("escalated", "failed"):
        assert _code(status, "abandoned_by_operator") == "abandoned_by_operator", status


@pytest.mark.invariant
def test_no_reason_or_an_unrecognized_one_is_the_fixed_generic_code():
    for status in ("escalated", "failed"):
        for reason in (None, "", PRIVATE):
            assert _code(status, reason) == "attempt_escalated"


SECRET = Blocker("o/other", 8, 4321, "secret title", *OPEN)
CANCELLED_SECRET = Blocker("o/other", 8, 4321, "secret title", *NOT_PLANNED)
WORK = "/api/v1/factory/work-items"


def decision(number, *blockers, **options):
    """What the poll or the reading job decided for issue ``number`` of o/r."""
    return replace(judge(*blockers, **options), issue=("o/r", number))


def names_number(value, number):
    """Whether a field of a parsed answer names issue ``number``. A time, a UUID and a record ID do not.

    Never search the raw answer for the number: the same digits can stand in a time or a UUID.
    """
    if isinstance(value, dict):
        return any(
            names_number(key, number)
            or not (isinstance(each, int) and re.fullmatch(r"(\w+_)?id", key)) and names_number(each, number)
            for key, each in value.items())
    if isinstance(value, list):
        return any(names_number(each, number) for each in value)
    if isinstance(value, str):
        return bool(re.search(rf"(^|[#/:\s]){number}(?![\w-])", value))
    return value == number


def secrets_named(answer):
    """What a parsed answer names of SECRET: the repository, the issue number and the title."""
    text = json.dumps(answer)
    return [SECRET.repository in text, names_number(answer, SECRET.number), SECRET.title in text]


def because(reason, number):
    case = REASONS[reason][0]
    return decision(number, **case) if isinstance(case, dict) else decision(
        number, issue(case[0]), facts={5: case[1]})


def held(evaluation):
    return {"dependency_hold": {**to_json(evaluation), "source": "poll", "status_note": "for everyone"},
            "dependency_checked_at": evaluation.observed_at}


@pytest_asyncio.fixture
async def world(factory_store, monkeypatch):
    """A campaign in o/r, and another team with o/other. ``app`` is the real one with required sign-in."""
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 0)
    ids = await campaign_team(factory_store, "one")
    ids.scope = ids.scopes["one"]
    await change(factory_store, TeamGithubScope, ids.scope, repo_owner="o", repo_name="r", base_ref="release/v4.7")
    async with factory_store.maker() as db:
        team = AgentTeamPreset(name="Other")
        db.add_all([team, *(GithubRepositoryName(name=name, repository_id=number, checked_at=START)
                            for name, number in (("o/r", 7), ("o/other", 8)))])
        await db.flush()
        other = TeamGithubScope(preset_id=team.id, repo_owner="o", repo_name="other", repo_path="/fake",
                                base_ref="main")
        slot = AgentTeamSlot(preset_id=ids.team, position=0, display_name="Builder", provider="codex-cli",
                             repo_id="fixture", repo_name="r", repo_path="/fake")
        db.add_all([other, slot])
        await db.commit()
        ids.other_team, ids.other, ids.slot = team.id, other.id, slot.id

    async def shown(*decisions, scope=ids.scope):
        async with factory_store.maker() as db:
            base_ref = (await db.get(TeamGithubScope, scope)).base_ref
            db.add_all(DependencyDisplayDecision(
                scope_id=scope, issue_number=each.issue[1], observed_at=each.observed_at,
                evaluation={**to_json(each), "base_ref": base_ref}) for each in decisions)
            await db.commit()

    ids.shown, ids.store = shown, factory_store
    with gated_app(factory_store.maker) as app:
        ids.app = app
        yield ids


@pytest_asyncio.fixture
async def person(world):
    async with world.store.maker() as db, member(world.app, db) as caller:
        yield caller


async def item_of(client, ids, number):
    """The same row from the list and from the details page."""
    row, = [row for row in (await page(client, ids))["items"] if row["item"]["issue_number"] == number]
    detail = (await client.get(f"{WORK}/{row['item']['id']}")).json()["work_item"]
    assert (detail.get("dependencies"), detail["waiting"]) == (row.get("dependencies"), row["waiting"])
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", get_args(HoldReason))
async def test_each_reason_with_and_without_a_work_item(world, person, reason):
    await add(world.store, work(world.scope, 1, pending_reason="no_free_workspace", **held(because(reason, 1))))
    await world.shown(because(reason, 2))
    await read(world.store, r=[1, 2])

    row = await item_of(person, world, 1)
    alone, = (await page(person, world))["campaign"]["not_started"]
    text = REASONS[reason][1].format("#5")
    for info in (row["dependencies"], alone["dependencies"]):
        assert (info["state"], info["reason"], info["text"]) == ("held", reason, text) and "cycle" not in info
    assert (row["category"], row["item"]["dispatch_status"]) == ("queued", "pending")
    assert row["waiting"] == {"actor": "unknown", "reason_code": "dependency_hold", "summary": text, "name": None}


DISK_WAIT = ("queued_low_disk", "A disk of the host is low on space, filling fast, or read-only. New work waits.")
MEMORY_WAIT = ("queued_low_memory", "The host is low on memory. New work waits.")
UNREAD_WAIT = ("queued_host_unread", "The factory reads the host after a start. New work waits until then.")
QUEUED_WAIT = ("work_queued", "Waiting for dispatch.")


@pytest.mark.asyncio
@pytest.mark.parametrize("as_person", [member, admin])
async def test_work_that_the_host_holds_says_why(world, monkeypatch, as_person):
    """#3451. The dispatcher stores one reason for an item: with disk and memory both low it is the disk."""
    monkeypatch.setattr(host_levels, "holds", lambda: Holds(False, frozenset({("8:1", "free_space")})))
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: 1)
    both_low = github_dispatch_service._host_wait_reason()
    waits = because(get_args(HoldReason)[0], 5)
    await add(world.store,
              work(world.scope, 1, pending_reason=both_low),
              work(world.scope, 2, pending_reason="queued_low_memory"),
              work(world.scope, 3, pending_reason="queued_low_disk", status_note=RESTORING_HOST_HOLDS_NOTE),
              work(world.scope, 4, "dispatched", pending_reason="queued_low_disk"),  # an old reason: not waiting
              work(world.scope, 6, pending_reason="queued_low_disk", **held(waits)))  # its blocker comes first
    await world.shown(waits)
    await read(world.store, r=[1, 2, 3, 4, 6])

    async with world.store.maker() as db, as_person(world.app, db) as caller:
        rows = {number: (await item_of(caller, world, number))["waiting"] for number in (1, 2, 3, 4, 6)}

    assert {number: (rows[number]["reason_code"], rows[number]["summary"]) for number in (1, 2, 3)} == {
        1: DISK_WAIT, 2: MEMORY_WAIT, 3: UNREAD_WAIT}
    assert rows[4]["reason_code"] == "owner_ack_required" and rows[6]["reason_code"] == "dependency_hold"
    assert {rows[number]["actor"] for number in (1, 2, 3)} == {"unknown"}


@pytest.mark.asyncio
@pytest.mark.parametrize("as_person", [member, admin])
@pytest.mark.parametrize("settled_baseline", [False, True])
async def test_approved_continuation_waits_for_host_before_delivery(factory_store, monkeypatch, as_person, settled_baseline):
    read_clock = 0.0
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 0)
    monkeypatch.setattr(shared_read_cache, "monotonic", lambda: read_clock)
    monkeypatch.setattr(admission_module, "monotonic", lambda: read_clock)
    monkeypatch.setattr(shared_read_cache, "heavy_read_admission", admission_module.HeavyReadAdmission())
    monkeypatch.setattr(operations_health_service, "_session", factory_store.maker)
    monkeypatch.setattr(projection, "hold_code", lambda: None)
    policy = host_settings.current().model_copy(update={"hold_memory": True, "memory_min_mb": 1024})
    monkeypatch.setattr(host_settings, "current", lambda: policy)
    exceptions = frozenset()
    monkeypatch.setattr(host_levels, "exceptions", lambda: exceptions)
    observe = Mock()
    monkeypatch.setattr(end_times, "observe_host_hold", observe)
    holds = Holds(False, frozenset({("private-device", "free_space")}))
    available = 1
    monkeypatch.setattr(host_levels, "holds", lambda: holds)
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: available)
    ids = factory_store.ids
    now = projection.utc_now().replace(tzinfo=None)
    async with factory_store.maker() as db:
        item = await db.get(GithubWorkItem, ids.by_status["escalated"])
        revision = await db.get(GithubAttemptScopeRevision, ids.revision)
        reason = "integration_update_conflict" if settled_baseline else "review_rounds_exhausted"
        item.escalation_reason = reason
        item.owner_slot_id = revision.owner_slot_id
        if settled_baseline:
            revision.status, revision.origin_kind, revision.completed_at = "completed", "scope_amendment", now
            item.active_scope_revision = revision.revision
            revision = GithubAttemptScopeRevision(work_item_id=item.id, dispatch_nonce=item.dispatch_nonce,
                revision=revision.revision + 1, owner_slot_id=revision.owner_slot_id, owner_member_id=revision.owner_member_id,
                phase="implementation", execution_target="workspace", summary=PRIVATE, allowed_paths=[], allowed_actions=[],
                allowed_commands=[], prohibited_actions=[], tool_fallbacks={}, baseline_head_sha="a" * 40,
                baseline_tree_sha="b" * 40, originating_escalation_reason=reason, expected_workspace_id=ids.workspace,
                expected_lease_token_hash=PRIVATE, max_failed_heads=1)
            db.add(revision)
        else:
            item.active_scope_revision = 0
        revision.originating_escalation_reason = reason
        revision.status = "approved"
        revision.approved_at, revision.expires_at = now, now + timedelta(hours=1)
        decision = MailMessage(body_markdown=PRIVATE)
        db.add(decision)
        await db.flush()
        approval = GithubApprovalRequest(work_item_id=item.id, request_kind="continuation",
            dispatch_nonce=item.dispatch_nonce, approval_round=1, owner_member_id=revision.owner_member_id,
            leader_member_id=ids.members[2], request_fingerprint=PRIVATE, status="approved",
            scope_revision_id=revision.id, decision_message_id=decision.id)
        db.add(approval)
        await db.flush()
        revision.approval_request_id = approval.id
        item_id, number, scope = item.id, item.issue_number, item.scope_id
        revision_id, approval_id, decision_id = revision.id, approval.id, decision.id
        await db.commit()

    async def shown(caller):
        nonlocal read_clock
        # Refill the real read budget independently of test-machine speed.
        read_clock += 60
        listing = await caller.get(WORK, params={"scope_id": scope, "issue_number": number})
        read_clock += 60
        detail = await caller.get(f"{WORK}/{item_id}")
        assert listing.status_code == detail.status_code == 200, (listing.text, detail.text)
        row, = listing.json()["items"]
        result = row["waiting"]
        assert result == detail.json()["work_item"]["waiting"]
        if settled_baseline:
            for projected in (row, detail.json()["work_item"]):
                assert projected["item"]["active_scope_revision"] == 1
                assert projected["item"]["active_scope_status"] == "completed"
        assert PRIVATE not in json.dumps(result) and "private-device" not in json.dumps(result)
        return result

    with gated_app(factory_store.maker) as app:
        async with factory_store.maker() as db, as_person(app, db) as caller:
            for current_holds, code, summary in (
                (holds, "continuation_low_disk", "A disk of the host is low on space, filling fast, or read-only. The approved continuation waits."),
                (Holds(False, frozenset()), "continuation_low_memory", "The host is low on memory. The approved continuation waits."),
                (Holds(True, frozenset()), "continuation_host_unread", "The factory reads the host after a start. The approved continuation waits until then."),
            ):
                holds = current_holds
                assert await shown(caller) == {"actor": "controller", "reason_code": code, "summary": summary, "name": None}

            holds, available = Holds(False, frozenset()), 4096
            assert (await shown(caller))["reason_code"] == "attempt_escalated"
            holds = Holds(False, frozenset({MEMORY_KEY}))
            exceptions = frozenset({MEMORY_KEY})
            assert (await shown(caller))["reason_code"] == "attempt_escalated"
            exceptions = frozenset()
            # Delivered continuations still need acknowledgment even while the host is held.
            await change(factory_store, GithubAttemptScopeRevision, revision_id, delivery_message_id=decision_id, delivered_at=now)
            result = await shown(caller)
            assert (result["actor"], result["reason_code"]) == ("owner", "continuation_ack_required")
            await change(factory_store, GithubAttemptScopeRevision, revision_id, delivery_message_id=None, delivered_at=None,
                         status="proposed")
            await change(factory_store, GithubApprovalRequest, approval_id, status="pending")
            result = await shown(caller)
            assert (result["actor"], result["reason_code"]) == ("leader", "approval_pending")
            await change(factory_store, GithubApprovalRequest, approval_id, status="approved")
            await change(factory_store, GithubAttemptScopeRevision, revision_id, status="approved", expires_at=now-timedelta(seconds=1))
            # The host hold can still credit the elapsed expiry; genuine expiry must hide the wait.
            with monkeypatch.context() as during_hold:
                during_hold.setattr(end_times, "open_after", lambda at: at - timedelta(minutes=2))
                assert (await shown(caller))["reason_code"] == "continuation_low_memory"
            assert (await shown(caller))["reason_code"] == "attempt_escalated"
            await change(factory_store, GithubAttemptScopeRevision, revision_id, expires_at=now+timedelta(hours=1), dispatch_nonce="stale")
            assert (await shown(caller))["reason_code"] == "attempt_escalated"
            await change(factory_store, GithubAttemptScopeRevision, revision_id, dispatch_nonce=item.dispatch_nonce,
                         origin_kind="scope_amendment")
            assert (await shown(caller))["reason_code"] == "attempt_escalated"
            await change(factory_store, GithubAttemptScopeRevision, revision_id, origin_kind="continuation",
                         recovery_checkpoint_stage="ack_hold")
            result = await shown(caller)
            assert (result["actor"], result["reason_code"]) == ("operator", "attempt_escalated")
            await change(factory_store, GithubAttemptScopeRevision, revision_id, recovery_checkpoint_stage=None,
                         originating_escalation_reason="abandoned_by_operator")
            await change(factory_store, GithubWorkItem, item_id, escalation_reason="abandoned_by_operator")
            assert (await shown(caller))["reason_code"] == "abandoned_by_operator"
            await change(factory_store, GithubWorkItem, item_id, escalation_reason=reason)
            await change(factory_store, GithubAttemptScopeRevision, revision_id, originating_escalation_reason=reason)
            monkeypatch.setattr(projection, "hold_code", lambda: "paused")
            result = await shown(caller)
            assert (result["actor"], result["reason_code"]) == ("operator", "attempt_escalated")
            observe.assert_not_called()


@pytest.mark.asyncio
async def test_unlabelled_issue_shows_label_and_blocker(world, person):
    """The reading job of this test cannot read links, and says so for #3. An issue without a decision says nothing."""
    await world.shown(decision(2, issue(OPEN)))
    await read(world.store, r=[2, 3, 4])
    async with world.store.maker() as db:
        await db.execute(delete(DependencyDisplayDecision).where(DependencyDisplayDecision.issue_number == 4))
        await db.commit()
    rows = (await page(person, world))["campaign"]["not_started"]
    assert {row["reason"] for row in rows} == {"dispatch_label_missing"}
    assert [row.get("dependencies", {}).get("text") for row in rows] == ["Waiting for #5", "Links not read", None]


@pytest.mark.asyncio
async def test_issue_with_the_ready_label_of_another_case_is_not_missing_the_label(world, person):
    async with world.store.maker() as db:
        label = (await db.get(TeamGithubScope, world.scope)).dispatch_label
    await read(world.store, labels={2: (label,)}, r=[2])
    await change(world.store, TeamGithubScope, world.scope, dispatch_label=label.upper())

    rows = (await page(person, world))["campaign"]["not_started"]

    assert [row["reason"] == "dispatch_label_missing" for row in rows] == [False]


@pytest.mark.asyncio
async def test_blocker_of_an_issue_with_the_ready_label_of_another_case_says_so(world, person):
    """#3670: #1 is queued, so its blocker #3, which has no label, shows that work waits for it."""
    async with world.store.maker() as db:
        label = (await db.get(TeamGithubScope, world.scope)).dispatch_label
    await world.shown(decision(1, issue(OPEN, 3)), decision(3))
    await read(world.store, labels={1: (label.upper(),)}, r=[1, 3])

    rows = {row["issue_number"]: row for row in (await page(person, world))["campaign"]["not_started"]}

    assert "dependencies" in rows[3]


@pytest.mark.asyncio
async def test_two_teams_whose_ready_labels_differ_only_in_case_get_the_warning(world, person):
    await change(world.store, AgentTeamPreset, world.team, autonomy_enabled=True)
    await change(world.store, AgentTeamPreset, world.other_team, autonomy_enabled=True)
    async with world.store.maker() as db:
        label = (await db.get(TeamGithubScope, world.scope)).dispatch_label
    await change(world.store, TeamGithubScope, world.other, repo_name="r", dispatch_label=label.upper())

    response = await person.get(f"/api/v1/factory/repositories/{world.scope}")

    assert response.status_code == 200, response.text
    assert response.json()["repository"]["overlap"] == {"state": "warning", "other_scope_ids": [world.other]}


@pytest.mark.asyncio
async def test_warning_for_started_item(world, person):
    """The item decides whether it has started, not the older decision. ``quiet``: nothing holds or warns these."""
    waits, moment = [issue(OPEN)], START + timedelta(hours=2)
    await add(world.store, work(world.scope, 1, "dispatched", first_brief_at=moment),
              work(world.scope, 2, first_brief_at=moment, **held(decision(2, *waits))),  # a retry
              work(world.scope, 3), work(world.scope, 4, "dispatched"),
              work(world.scope, 5, "merged", first_brief_at=moment, auto_merged_at=moment, **held(decision(5, *waits))))
    await world.shown(*(decision(number, *waits) for number in (1, 3, 4, 5)))
    for number, code in ((1, "owner_ack_required"), (2, "work_queued")):
        row = await item_of(person, world, number)
        info = row["dependencies"]
        assert (info["state"], info["text"]) == ("warning", "Started before #5 was linked")
        assert row["waiting"]["reason_code"] == code
    for quiet in (3, 4, 5):
        assert "dependencies" not in await item_of(person, world, quiet)


async def with_secrets(world):
    """#1 waits for the issue of o/other, and #2, which has no work item, is in a cycle with it."""
    await add(world.store, work(world.scope, 1, **held(decision(1, SECRET))))
    await world.shown(decision(2, SECRET))
    await world.shown(replace(judge(issue(OPEN, 2), target=BaseTarget("o/other", 8, "main", None)),
                              issue=("o/other", 4321)), scope=world.other)
    await read(world.store, r=[1, 2])
    async with world.store.maker() as db:
        item = await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.scope_id == world.scope))
    return WORK + f"?campaign_id={world.campaign}", f"{WORK}/{item}"


@pytest.mark.parametrize("answer, named", [
    ({"number": 4321}, True),
    ({"cycle": [3, 4321]}, True),
    ({"text": "o/other#4321 and #2 wait for each other"}, True),
    ({"url": "https://github.com/o/other/issues/4321"}, True),
    ({"items": {"4321": "open"}}, True),
    ({"updated_at": "2026-09-01T13:00:00.432100Z", "read_at": "2026-09-01T13:00:00.004321Z"}, False),
    ({"key": "0f8a1b2c-4321-4abc-8def-0123456789ab", "nonce": "4321abcd-0000-4000-8000-00000000ab12"}, False),
    ({"id": 4321, "work_item_id": 4321}, False),
])
def test_the_hidden_number_is_found_only_as_a_reference(answer, named):
    assert names_number(answer, 4321) is named


def acting_for(monkeypatch, *teams):
    """The read gate finds a live Supervisor pane that acts for these teams."""
    caller = SupervisorCaller(101, 41, 31, frozenset(teams))
    monkeypatch.setattr(read_authority, "resolve_supervisor_caller", AsyncMock(return_value=caller))
    return {SESSION_HEADER: "101"}


@pytest.mark.asyncio
@pytest.mark.parametrize("full_first", [True, False], ids=["full-first", "limited-first"])
@pytest.mark.parametrize("kind", ["Supervisor", "agent", "nobody", "wrong key"])
async def test_two_readers_in_both_orders(world, monkeypatch, kind, full_first):
    """Also the details hide what the list hides. Only a Supervisor reads them so: the others are refused."""
    refusal = {"agent": "signin_required", "nobody": "signin_required", "wrong key": "operator_token_invalid"}.get(kind)
    paths = await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    pane = acting_for(monkeypatch, world.team) if kind == "Supervisor" else {}
    headers = {"X-Synth-City-Operator-Token": "synthetic-wrong-key"} if kind == "wrong key" else pane
    async with world.store.maker() as db, world.store.maker() as other, emergency_key(world.app) as full, (
            agent(world.app, other, slot_id=world.slot) if kind == "agent" else anonymous(world.app)) as limited:
        for path in paths:
            for caller in ((full, limited) if full_first else (limited, full)) * 2:
                answer = await caller.get(path, headers=headers if caller is limited else {})
                if caller is limited and refusal:
                    assert (answer.status_code, answer.json()) == (401, {"detail": refusal})
                    continue
                assert answer.status_code == 200, answer.text
                named = secrets_named(answer.json())
                assert named == [caller is full] * 3, (path, named)
                assert (HIDDEN_TEXT in answer.text) is (caller is limited)
                if path == paths[0]:
                    cycle = answer.json()["campaign"]["not_started"][0]["dependencies"]
                    assert (cycle["reason"], cycle["cycle"]["hidden"]) == ("cycle", caller is limited)
                    assert cycle["text"] == ("o/other#4321 and #2 wait for each other" if caller is full else
                                             "#2 and an issue in another repository wait for each other")


@pytest.mark.asyncio
@pytest.mark.parametrize("change_of", ["scope", "name", "team"])
async def test_scope_change_ends_the_cached_answer(world, monkeypatch, change_of):
    """The answer from before stays in the cache, but this reader has no way to it: not with the old tag either."""
    paths = await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    pane = acting_for(monkeypatch, world.team, world.other_team)
    async with world.store.maker() as db, member(world.app, db) as user, anonymous(world.app) as supervisor:
        callers = [(supervisor, pane)] + [(user, {})] * (change_of != "team")
        before = {}
        for path in paths:
            for caller, headers in callers:
                answer = await caller.get(path, headers=headers)
                assert all(secrets_named(answer.json())), answer.text
                before[path, caller] = answer.headers["etag"]
                again = await caller.get(path, headers=headers | {"If-None-Match": answer.headers["etag"]})
                assert again.status_code == 304
        if change_of == "scope":
            await db.execute(delete(TeamGithubScope).where(TeamGithubScope.id == world.other))
        elif change_of == "name":
            await db.execute(update(GithubRepositoryName).where(
                GithubRepositoryName.name == "o/other").values(conflict=True))
        else:
            acting_for(monkeypatch, world.team)
        await db.commit()
        for (path, caller), tag in before.items():
            answer = await caller.get(path, headers=dict(callers)[caller] | {"If-None-Match": tag})
            assert answer.status_code == 200 and not any(secrets_named(answer.json()))
            assert HIDDEN_TEXT in answer.text


@pytest.mark.asyncio
async def test_conflict_of_the_own_name_ends_the_cached_answer(world, monkeypatch):
    """A Supervisor sees only the item's own repository. With two numbers nobody knows which one that is."""
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    await add(world.store, work(world.scope, 1, **held(decision(1, issue(OPEN)))))
    path = f"{WORK}?scope_id={world.scope}"
    pane = acting_for(monkeypatch, world.team)
    async with anonymous(world.app) as supervisor:
        assert "Waiting for #5" in (await supervisor.get(path, headers=pane)).text
        async with world.store.maker() as db:
            await db.execute(update(GithubRepositoryName).where(
                GithubRepositoryName.name == "o/r").values(conflict=True))
            await db.commit()
        answer = (await supervisor.get(path, headers=pane)).text
    assert HIDDEN_TEXT in answer and "issue 5" not in answer


@pytest.mark.asyncio
async def test_finished_campaign_says_nothing_of_today(world, person):
    await with_secrets(world)
    await change(world.store, Campaign, world.campaign, status="finished", finished_at=END)
    body = await page(person, world)
    assert numbers(body["items"]) == [1] and numbers(body["campaign"]["not_started"]) == [2]
    assert body["items"][0]["waiting"]["reason_code"] == "work_queued"
    assert "dependencies" not in json.dumps(body) and not any(secrets_named(body))


@pytest.mark.asyncio
async def test_old_fields_are_unchanged(member_client, factory_store):
    """fixtures/v461_work_answers.json has the answers of v4.6.1 for the same rows. A hold changes ``waiting``
    and takes the position away."""
    recorded = json.loads((Path(__file__).parents[1] / "fixtures" / "v461_work_answers.json").read_text())
    before = {**recorded["list"], "items": recorded["items"]}
    for params in ({}, {"dependency": "false"}):
        assert (await member_client.get(WORK, params={"limit": 13, **params})).json() == before
    escalated = factory_store.ids.by_status["escalated"]
    assert (await member_client.get(f"{WORK}/{escalated}")).json() == recorded["detail"]

    row = next(row for row in before["items"] if row["item"]["dispatch_status"] == "pending")
    hold = held(replace(judge(issue(OPEN)), issue=("fixture/shared", row["item"]["issue_number"])))
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == row["item"]["id"]).values(
            **hold, updated_at=datetime(2026, 9, 30, 12)))
        await db.commit()
    after = (await member_client.get(f"{WORK}/{row['item']['id']}")).json()["work_item"]
    assert after.pop("dependencies")["state"] == "held"
    assert after.pop("waiting")["reason_code"] == "dependency_hold" and row.pop("waiting")
    assert row.pop("owner_queue_position")
    assert after == row


async def with_conflict(world, name):
    async with world.store.maker() as db:
        await db.execute(update(GithubRepositoryName).where(GithubRepositoryName.name == name).values(conflict=True))
        await db.commit()


ATTENTION = {"blocker_unknown", "repository_unresolved", "blocker_cancelled", "blocker_reopened", "merge_unproven",
             "merge_not_in_base"}


async def problems(client, headers=None, **params):
    answer = await client.get(WORK, params={"dependency": "true", **params}, headers=headers or {})
    assert answer.status_code == 200, answer.text
    return answer


@pytest.mark.asyncio
async def test_filter_reaches_every_problem(world, person):
    """What someone must act on, and nothing that only waits, is only warned of or is finished."""
    moment, reasons = START + timedelta(hours=2), dict(enumerate(get_args(HoldReason), 1))
    marked = replace(because("links_unread", 27), results=judge(mark=issue(NOT_PLANNED), mark_event_id=1).results)
    await add(world.store,
              *(work(world.scope, number, **held(because(reason, number))) for number, reason in reasons.items()),
              work(world.scope, 21, **held(decision(21, issue(OPEN, 22)))),  # #22 has no work item
              work(world.scope, 23, "dispatched", first_brief_at=moment),
              work(world.scope, 24, **held(decision(24, issue(OPEN, 23)))),
              work(world.scope, 25, "dispatched", first_brief_at=moment),
              work(world.scope, 26, "merged", first_brief_at=moment, auto_merged_at=moment,
                   **held(decision(26, issue(NOT_PLANNED)))),
              work(world.scope, 27, **held(marked)))
    await world.shown(*(because(reason, 10 + number) for number, reason in reasons.items()),
                      decision(22, issue(OPEN, 21)), decision(23, issue(OPEN, 24)),
                      decision(25, issue(NOT_PLANNED)), decision(26, issue(NOT_PLANNED)))
    await read(world.store, r=[*reasons, *(10 + number for number in reasons), *range(21, 28)])
    acts = [number for number, reason in reasons.items() if reason in ATTENTION]
    assert len(acts) == 6

    whole, body = await page(person, world), await page(person, world, dependency="true")
    assert numbers(body["items"]) == [*acts, 21, 23, 24, 27]
    assert numbers(body["campaign"]["not_started"]) == [*(10 + number for number in acts), 22]
    assert body["total"] == body["counts"]["total"] == len(body["items"]) and body["filters"]["dependency"] is True
    for same in ("in_scope", "done", "counts"):
        assert body["campaign"][same] == whole["campaign"][same], same
    assert numbers((await problems(person, category="active")).json()["items"]) == [23]

    await change(world.store, Campaign, world.campaign, status="finished", finished_at=END)
    body = await page(person, world, dependency="true")
    assert (body["items"], body["total"], body["campaign"]["not_started"]) == ([], 0, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["updated", "status", "priority", "queue"])
async def test_filter_pages_while_an_item_changes(world, person, order):
    """Between two pages the last item of the page and the next one are solved, and one that was shown is updated."""
    await add(world.store, *(work(
        world.scope, number, owner_slot_id=world.slot, dispatch_priority=number,
        updated_at=START + timedelta(minutes=number),
        **held(decision(number, issue(NOT_PLANNED if number % 2 else OPEN)))) for number in range(1, 12)))
    params = {"limit": 2, **({"owner_slot_id": world.slot, "category": "queued"} if order == "queue" else
                             {"sort": order})}

    async def rest(cursor=None):
        pages = []
        while cursor or not pages:
            body = (await problems(person, **params, **({"cursor": cursor} if cursor else {}))).json()
            assert body["has_more"] is (body["next_cursor"] is not None) and body["items"]
            pages.append(body)
            cursor = body["next_cursor"]
        assert len({body["total"] for body in pages}) == 1
        return pages[0]["total"], [row["item"]["issue_number"] for body in pages for row in body["items"]]

    total, shown = await rest()
    assert total == 6 and sorted(shown) == [1, 3, 5, 7, 9, 11]
    first = (await problems(person, **params)).json()
    refused = await person.get(WORK, params={**params, "cursor": first["next_cursor"]})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "invalid_cursor")

    async with world.store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.issue_number.in_(shown[1:3])).values(
            dependency_hold=None))
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.issue_number == shown[0]).values(
            updated_at=START + timedelta(days=2)))
        await db.commit()
    if order == "queue":  # its cursor never crosses a changed queue
        answer = await person.get(WORK, params={"dependency": "true", **params, "cursor": first["next_cursor"]})
        assert (answer.status_code, answer.json()["detail"]["code"]) == (422, "invalid_cursor")
    else:
        assert await rest(first["next_cursor"]) == (4, shown[3:])
    assert sorted((await rest())[1]) == sorted([shown[0], *shown[3:]])


@pytest.mark.asyncio
@pytest.mark.parametrize("full_first", [True, False], ids=["full-first", "limited-first"])
async def test_filter_shows_each_reader_only_their_own(world, monkeypatch, full_first):
    """The other team's item is in no list, total or page of a limited Supervisor, and its issue has no name there."""
    await with_secrets(world)
    await add(world.store, work(world.scope, 3, **held(decision(3, CANCELLED_SECRET))), work(world.other, 4321, **held(replace(
        judge(issue(OPEN, 2), target=BaseTarget("o/other", 8, "main", None)), issue=("o/other", 4321)))))
    await read(world.store, at=START + timedelta(days=2), r=[1, 2, 3])  # a newer reading, with #3
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    pane = acting_for(monkeypatch, world.team)
    async with emergency_key(world.app) as full, anonymous(world.app) as limited:
        for caller in ((full, limited) if full_first else (limited, full)) * 2:
            headers = {} if caller is full else pane
            every = await problems(caller, headers)
            one = (await problems(caller, headers, limit=1)).json()
            campaign = await problems(caller, headers, campaign_id=world.campaign)
            expected = [3, 4321] if caller is full else [3]
            assert numbers(every.json()["items"]) == expected
            assert (every.json()["total"], one["total"]) == (len(expected),) * 2
            assert (one["has_more"], one["next_cursor"] is None) == (caller is full, caller is limited)
            assert numbers(campaign.json()["items"]) == [3]
            assert numbers(campaign.json()["campaign"]["not_started"]) == [2]
            for answer in (every, campaign):
                named = secrets_named(answer.json())
                assert any(named) is (caller is full), named
                assert (HIDDEN_TEXT in answer.text) is (caller is limited)
        await with_conflict(world, "o/other")  # the same caller, and the answer from before is still in the cache
        answer = await problems(full, campaign_id=world.campaign)
        assert numbers(answer.json()["items"]) == [3] and HIDDEN_TEXT in answer.text
        assert not any(secrets_named(answer.json()))


@pytest.mark.asyncio
async def test_filter_follows_the_answer_of_the_reader(world, person, monkeypatch):
    """The filter knows only what the answer says to this reader. An item without an answer is not listed or counted."""
    await add(world.store, *(work(world.scope, number, **held(decision(number, blocker))) for number, blocker in (
        (1, CANCELLED_SECRET), (2, issue(NOT_PLANNED)))))
    assert numbers((await problems(person)).json()["items"]) == [1, 2]
    project = work_dependencies.project

    def silent(evaluation, reader, *, held):
        return None if evaluation.issue[1] == 1 else project(evaluation, reader, held=held)

    monkeypatch.setattr(work_dependencies, "project", silent)
    body = (await problems(person)).json()
    assert (numbers(body["items"]), body["total"]) == ([2], 1)


@pytest.mark.asyncio
async def test_mail_answer_hides_an_outside_blocker(world, monkeypatch):
    """The raw answer of ``synth_city_list_work_items``, for an agent whose team does not have the other repository."""
    await with_secrets(world)
    await add(world.store, work(world.scope, 3, **held(decision(3, issue(OPEN)))))
    path = f"/api/v1/agent-teams/presets/{world.team}/github-work-items"
    async with world.store.maker() as db, world.store.maker() as other, emergency_key(world.app) as full, agent(
            world.app, other, slot_id=world.slot) as limited:
        answers = [await caller.get(path) for caller in (full, limited)]
    everything, answer = (response.json() for response in answers)
    monkeypatch.setattr(shim, "_ensure_registered", lambda: {
        "ok": True, "data": {"member": {"team_preset_id": world.team}}})
    monkeypatch.setattr(shim, "_dispatch_request", lambda *_, **__: {"ok": True, "data": answer})

    tool = shim.synth_city_list_work_items(status="pending")

    assert all(secrets_named(everything))
    assert "dependency_hold" not in json.dumps([answer, tool]) and not any(secrets_named([answer, tool]))
    assert {row["issue_number"]: row["dependencies"]["text"] for row in tool["items"]} == {
        1: HIDDEN_TEXT, 3: "Waiting for #5"}
