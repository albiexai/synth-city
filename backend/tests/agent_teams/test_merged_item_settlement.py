"""#920: one failing item never discards another item's poll work, and a merged PR settles its item."""
from __future__ import annotations

import logging
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.database import get_db
from app.models.database import (
    Base, FactoryAuditEvent, GithubApprovalRequest, GithubAttemptScopeRevision, GithubHeadReview, GithubMaintenanceEvent,
    GithubWorkItem, MailTeamMember,
)
from app.services.github_approval_service import github_approval_service
from app.services.github_terminal_revision_service import TERMINAL_ITEMS, finalize_merged_item, finalize_merged_preview
from app.services.github_verification_service import github_verification_service
from app.services.github_watcher_service import github_watcher_service
from tests.agent_teams.test_github_verification_service import (  # noqa: F401  (fixtures and helpers shared with the verification tests)
    _Client, _escalated_merge_fixture, _implementation_revision, _item, _owner, _row_values, _scope, _database, db,
)
from tests.agent_teams.test_github_watcher_service import _FakeClient, _issue, _make_scope
from tests.agent_teams.test_head_acceptance import twin  # noqa: F401
from tests.auth_clients import admin, gated_app

LABEL = "claude-deck-ready"


def _closed(number):
    return dict(_issue(number, [LABEL]), state="closed")


async def _active_item(db, scope, number, **values):
    item = GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title=f"issue {number}", issue_url="u",
                          github_updated_at=datetime.utcnow(), dispatch_status="dispatched", dispatch_nonce=f"n{number}",
                          **values)
    db.add(item)
    await db.commit()
    return item


async def _numbers(db):
    return sorted(row.issue_number for row in (await db.execute(select(GithubWorkItem))).scalars().all())


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_closed_issue_that_loses_its_claim_does_not_discard_a_newly_admitted_issue(db):
    scope = await _make_scope(db)
    await _active_item(db, scope, 1, retry_requested_at=datetime.utcnow())  # a live retry: the guarded claim is lost
    client = _FakeClient(labeled=[_issue(2, [LABEL])], by_number={1: _closed(1)})
    await github_watcher_service.poll_scope(db, scope, client)
    assert await _numbers(db) == [1, 2]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_exception_in_one_completion_is_logged_with_the_item_id_and_isolated(db, monkeypatch, caplog):
    scope = await _make_scope(db)
    failing = await _active_item(db, scope, 1)
    healthy = await _active_item(db, scope, 3)
    failing_id, healthy_id = failing.id, healthy.id  # plain ints: the isolated rollback expires the rows
    original = github_watcher_service._complete_and_notify

    async def explode_for_one(db_, scope_, item, **kwargs):
        if item.id == failing_id:
            raise RuntimeError("completion exploded")
        return await original(db_, scope_, item, **kwargs)

    monkeypatch.setattr(github_watcher_service, "_complete_and_notify", explode_for_one)
    client = _FakeClient(labeled=[_issue(2, [LABEL])], by_number={1: _closed(1), 3: _closed(3)})
    with caplog.at_level(logging.WARNING):
        await github_watcher_service.poll_scope(db, scope, client)
    assert await _numbers(db) == [1, 2, 3]
    assert (await db.get(GithubWorkItem, healthy_id, populate_existing=True)).dispatch_status == "completed"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(f"work item {failing_id}" in message for message in warnings)
    assert not any(f"work item {healthy_id}" in message for message in warnings)  # the healthy item did not fail


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_poll_time_is_never_advanced_over_discarded_upserts(db, monkeypatch):
    scope = await _make_scope(db)

    async def recheck_that_rolls_back(db_, scope_, client_, *, milestone=None):
        await db_.rollback()
        await db_.refresh(scope_)  # as every rollback path in the watcher does

    monkeypatch.setattr(github_watcher_service, "_recheck_active_items", recheck_that_rolls_back)
    await github_watcher_service.poll_scope(db, scope, _FakeClient(labeled=[_issue(2, [LABEL])]))
    await db.refresh(scope)
    assert await _numbers(db) == [2] or scope.last_polled_at is None


MERGED = dict(state="closed", merged=True, merged_at="2026-11-14T04:12:07Z")


async def _submitted(db, *, unacknowledged_amendment, pull_head="sha", pull=None):
    """A verifying item with a submitted revision (submitted head 'sha') and a PR that GitHub reports as given."""
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
                       dispatch_nonce="attempt-1", active_scope_revision=1, attempt_phase="implementation",
                       ack_received_at=None if unacknowledged_amendment else datetime.utcnow())
    revision, workspace = await _implementation_revision(db, scope, item, slot, member)
    if unacknowledged_amendment:  # the owner has not acknowledged an amendment: process_scope used to skip the item
        await db.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision.id)
                         .values(origin_kind="scope_amendment"))
        await db.commit()
    client = _Client()
    client.pull.update(pull or MERGED)
    client.pull["head"] = dict(client.pull["head"], sha=pull_head)
    return scope, item, revision, workspace, client


async def _tick(db, scope, client, *rows):
    await github_verification_service.process_scope(db, scope, client=client)
    for row in rows:
        await db.refresh(row)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_pr_merged_at_the_submitted_head_settles_the_item_and_its_revision():
    for unacknowledged_amendment in (False, True):
        async with _database() as db:
            scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=unacknowledged_amendment)
            await _tick(db, scope, client, item, revision)
            assert item.dispatch_status == "merged" and item.dispatch_status in TERMINAL_ITEMS  # releasable
            assert revision.status == "completed" and revision.completed_at is not None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_pr_merged_at_a_different_head_escalates_with_both_heads_named():
    for unacknowledged_amendment in (False, True):
        async with _database() as db:
            scope, item, revision, workspace, client = await _submitted(
                db, unacknowledged_amendment=unacknowledged_amendment, pull_head="other-head")
            await _tick(db, scope, client, item, revision)
            assert item.dispatch_status == "escalated" and item.escalation_reason == "continuation_invalid_state"
            assert "other-head" in item.status_note and "sha" in item.status_note and "no merge was recorded" in item.status_note
            assert revision.status == "superseded"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_pr_merged_at_an_accepted_head_settles_even_when_it_is_not_the_submitted_head(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True, pull_head="accepted-head")
    db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce="attempt-1", pr_number=5, head_sha="accepted-head",
                            scope_revision=1, reviewer_member_id=1, verdict="accepted", summary="ok",
                            evidence_url="https://github.com/o/r/pull/5#pullrequestreview-1"))
    await db.commit()
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged" and revision.status == "completed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_merged_pr_with_no_revision_keeps_its_existing_settlement_at_any_head(db):
    scope = await _scope(db)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, dispatch_nonce="attempt-1")
    client = _Client()
    client.pull.update(MERGED)
    client.pull["head"] = dict(client.pull["head"], sha="some-other-head")
    await _tick(db, scope, client, item)
    assert item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("unacknowledged_amendment,state,merged,merged_at,item_status,revision_status", [
    (True, "open", False, None, "verifying", "submitted"),            # the skip still holds for a live PR
    (True, "closed", False, None, "verifying", "submitted"),          # and for a closed-unmerged one: only merges settle here
    (False, "closed", False, None, "escalated", "superseded"),        # the existing closed-unmerged behavior
])
async def test_open_and_closed_unmerged_pulls_are_unchanged(db, unacknowledged_amendment, state, merged, merged_at,
                                                           item_status, revision_status):
    scope, item, revision, workspace, client = await _submitted(
        db, unacknowledged_amendment=unacknowledged_amendment, pull=dict(state=state, merged=merged, merged_at=merged_at))
    await _tick(db, scope, client, item, revision)
    assert (item.dispatch_status, revision.status) == (item_status, revision_status)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision", "item"])
async def test_a_change_during_the_awaited_pr_read_stops_the_settlement(twin, change):
    db, maker = twin
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    original = client.get_pull
    revision_id, item_id = revision.id, item.id

    async def racing(owner, repo, number):
        if not racing.done:
            racing.done = True
            async with maker() as other:  # another connection settles the attempt while GitHub is awaited
                if change == "revision":
                    await other.execute(update(GithubAttemptScopeRevision)
                                        .where(GithubAttemptScopeRevision.id == revision_id).values(status="superseded"))
                else:
                    await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                                        .values(dispatch_nonce="a-newer-attempt"))
                await other.commit()
        return await original(owner, repo, number)

    racing.done = False
    client.get_pull = racing
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status != "merged"
    assert revision.status != "completed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_pr_that_is_no_longer_merged_at_the_second_read_settles_nothing():
    for unacknowledged_amendment in (False, True):
        async with _database() as db:
            await _assert_a_pr_that_is_no_longer_merged_at_the_second_read_settles_nothing(
                db, unacknowledged_amendment,
            )


async def _assert_a_pr_that_is_no_longer_merged_at_the_second_read_settles_nothing(db, unacknowledged_amendment):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=unacknowledged_amendment)
    original = client.get_pull
    calls = []

    async def second_read_differs(owner, repo, number):
        # the poll reads the merged PR once; the settlement reads it again right before its claim
        calls.append(number)
        pull = await original(owner, repo, number)
        return pull if len(calls) == 1 else dict(pull, state="open", merged=False, merged_at=None)

    client.get_pull = second_read_differs
    await _tick(db, scope, client, item, revision)
    assert len(calls) >= 2  # the second read happened
    assert item.dispatch_status != "merged" and revision.status != "completed"


# --- review batch 1: every outcome is fenced against the context the decision was made on ------------------------

HEADS = [("sha", "the submitted head"), ("unaccepted-head", "a head nobody submitted or accepted")]


def _on_second_read(client, change):
    """Run ``change`` (async, no arguments) when the settlement makes its own fresh PR read, then return the pull."""
    original = client.get_pull
    calls = []

    async def read(owner, repo, number):
        calls.append(number)
        if len(calls) == 2:
            await change()
        return await original(owner, repo, number)

    client.get_pull = read
    return calls


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_final_pr_response_is_fully_revalidated_and_a_stable_one_still_settles():
    for stopped in (True, False):
        async with _database() as db:
            await _assert_the_final_pr_response_is_fully_revalidated_and_a_stable_one_still_settles(
                db, stopped,
            )


async def _assert_the_final_pr_response_is_fully_revalidated_and_a_stable_one_still_settles(db, stopped):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=stopped)
    original = client.get_pull
    calls = []

    async def second_response_targets_another_base(owner, repo, number):
        calls.append(number)
        pull = await original(owner, repo, number)
        return dict(pull, base=dict(pull["base"], ref="unapproved-target")) if len(calls) == 2 else pull

    client.get_pull = second_response_targets_another_base
    events_before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "verifying" and revision.status == "submitted"  # number and SHA unchanged, base not
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == events_before  # no fact written
    client.get_pull = original  # a stable second response settles, so the refusal above is the identity check
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged" and revision.status == "completed"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("head,_why", HEADS)
async def test_a_submitted_head_that_changes_during_the_read_stops_both_outcomes(twin, stopped, head, _why):
    db, maker = twin
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=stopped, pull_head=head)
    revision_id = revision.id

    async def another_head_is_submitted():
        async with maker() as other:
            await other.execute(update(GithubAttemptScopeRevision).where(GithubAttemptScopeRevision.id == revision_id)
                                .values(submitted_head_sha="newly-submitted-head"))
            await other.commit()

    events_before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    _on_second_read(client, another_head_is_submitted)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "verifying"  # not merged, not escalated
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == events_before  # no fact written
    assert revision.status == "submitted" and revision.submitted_head_sha == "newly-submitted-head"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("head,_why", HEADS)
async def test_a_replaced_attempt_is_not_touched_by_either_outcome(twin, stopped, head, _why):
    db, maker = twin
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=stopped, pull_head=head)
    item_id = item.id

    async def the_attempt_is_replaced():
        async with maker() as other:
            await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == item_id)
                                .values(dispatch_nonce="replacement-attempt", dispatch_status="dispatched"))
            await other.commit()

    events_before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    _on_second_read(client, the_attempt_is_replaced)
    await _tick(db, scope, client, item, revision)
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == events_before  # no fact written
    assert (item.dispatch_status, item.dispatch_nonce, item.escalation_reason) == ("dispatched", "replacement-attempt", None)
    assert revision.status == "submitted"  # the old revision was not superseded by a stale handler


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision_cancelled", "scope_repository", "dispatch_base"])
async def test_a_finalize_refuses_a_context_that_changes_during_its_final_read(twin, change):
    from app.models.database import TeamGithubScope
    db, maker = twin
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    ids = dict(revision=revision.id, scope=scope.id, item=item.id)
    note_before = item.status_note
    reads = []

    async def read():
        reads.append(1)
        if len(reads) == 2:  # the final read before the write
            async with maker() as other:
                if change == "revision_cancelled":
                    await other.execute(update(GithubAttemptScopeRevision)
                                        .where(GithubAttemptScopeRevision.id == ids["revision"]).values(status="cancelled"))
                elif change == "scope_repository":
                    await other.execute(update(TeamGithubScope).where(TeamGithubScope.id == ids["scope"])
                                        .values(repo_name="changed-repository"))
                else:
                    await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == ids["item"])
                                        .values(dispatch_base_ref="changed-base"))
                await other.commit()
        return dict(client.pull, merge_commit_sha=MERGE_SHA)

    with pytest.raises(ValueError, match="finalize_merged_context_changed"):
        await finalize_merged_item(db, item, scope, read, expected_context_sha256=digest,
                                   operation_id="race-op", reason=REASON)
    await db.rollback()
    await db.refresh(item); await db.refresh(revision)
    assert item.dispatch_status == "verifying" and item.status_note == note_before  # nothing was written
    assert revision.status == ("cancelled" if change == "revision_cancelled" else "submitted")
    assert await db.scalar(select(func.count()).select_from(GithubMaintenanceEvent)) == 0  # the operation key is unused


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("head,_why", HEADS)
async def test_a_scope_change_during_the_read_stops_both_outcomes(twin, stopped, head, _why):
    from app.models.database import TeamGithubScope
    db, maker = twin
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=stopped, pull_head=head)
    scope_id = scope.id

    async def the_repository_changes():
        async with maker() as other:
            await other.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(repo_name="elsewhere"))
            await other.commit()

    events_before = await db.scalar(select(func.count()).select_from(FactoryAuditEvent))
    _on_second_read(client, the_repository_changes)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "verifying" and revision.status == "submitted"
    assert await db.scalar(select(func.count()).select_from(FactoryAuditEvent)) == events_before


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_merge_fact_comes_from_the_verified_final_response():
    for stopped in (True, False):
        async with _database() as db:
            await _assert_the_merge_fact_comes_from_the_verified_final_response(db, stopped)


async def _assert_the_merge_fact_comes_from_the_verified_final_response(db, stopped):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=stopped)
    original = client.get_pull
    calls = []

    async def merge_time_differs_on_the_second_read(owner, repo, number):
        calls.append(number)
        pull = await original(owner, repo, number)
        return dict(pull, merged_at="2026-11-14T04:12:09Z") if len(calls) == 2 else pull  # first read: 04:12:07Z

    client.get_pull = merge_time_differs_on_the_second_read
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged"
    times = {event.fact_time for event in (await db.execute(select(FactoryAuditEvent))).scalars().all() if event.fact_time}
    assert datetime(2026, 11, 14, 4, 12, 9) in times and datetime(2026, 11, 14, 4, 12, 7) not in times


# --- the operator finalizes a merged item that the poll cannot settle -------------------------------------------

MERGE_SHA = "c" * 40
REASON = "Merged by hand at the accepted head; the poll cannot settle it."


def _reader(client, **extra):
    async def read_pull():
        return dict(client.pull, merge_commit_sha=MERGE_SHA, **extra)
    return read_pull


async def _finalize(db, scope, item, client, *, digest=None, operation="op-1", reason=REASON):
    if digest is None:
        digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    return await finalize_merged_item(db, item, scope, _reader(client), expected_context_sha256=digest,
                                      operation_id=operation, reason=reason)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_preview_gives_fresh_merge_evidence_and_a_context_digest_without_private_values(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    preview = await finalize_merged_preview(db, item, scope, _reader(client))
    assert preview["pr_number"] == 5 and preview["merged_head_sha"] == "sha" and preview["merge_commit_sha"] == MERGE_SHA
    assert len(preview["context_sha256"]) == 64
    assert f"lease-{item.id}" not in str(preview) and "attempt-1" not in str(preview)  # the lease token and nonce


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_settles_the_item_and_revision_and_records_the_operation(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    result = await _finalize(db, scope, item, client)
    await db.refresh(item); await db.refresh(revision)
    assert result["status"] == "finalized"
    assert item.dispatch_status == "merged" and item.dispatch_status in TERMINAL_ITEMS  # releasable
    assert revision.status == "completed"
    assert "operator" in item.status_note and "Merged by hand" in item.status_note
    event = (await db.execute(select(GithubMaintenanceEvent))).scalars().one()
    assert event.operation_id == "finalize_merged:op-1" and event.work_item_id == item.id
    assert workspace.leased_item_id == item.id  # the finalize releases nothing; the owner releases normally


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_refuses_a_pr_that_is_not_merged():
    for pull, code in (
        (dict(state='open', merged=False, merged_at=None), 'finalize_merged_not_merged'),
        (dict(state='closed', merged=False, merged_at=None), 'finalize_merged_not_merged'),
    ):
        async with _database() as db:
            scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True, pull=pull)
            with pytest.raises(ValueError, match=code):
                await _finalize(db, scope, item, client, digest="a" * 64)
            await db.refresh(item)
            assert item.dispatch_status == "verifying"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_refuses_a_missing_reason_a_stale_digest_and_a_terminal_item(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    with pytest.raises(ValueError, match="finalize_merged_reason_required"):
        await _finalize(db, scope, item, client, reason="   ")
    with pytest.raises(ValueError, match="finalize_merged_context_changed"):
        await _finalize(db, scope, item, client, digest="b" * 64)
    await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == item.id).values(dispatch_status="merged"))
    await db.commit(); await db.refresh(item)
    with pytest.raises(ValueError, match="finalize_merged_item_terminal"):
        await _finalize(db, scope, item, client, digest="a" * 64)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_refuses_when_the_pr_changes_between_the_preview_and_the_write(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    client.pull["head"] = dict(client.pull["head"], sha="a-different-head")  # the fresh read now shows another head
    with pytest.raises(ValueError, match="finalize_merged_context_changed"):
        await finalize_merged_item(db, item, scope, _reader(client), expected_context_sha256=digest,
                                   operation_id="op-2", reason=REASON)
    await db.refresh(item)
    assert item.dispatch_status == "verifying"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_exact_replay_is_idempotent_and_a_changed_replay_conflicts(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    first = await _finalize(db, scope, item, client, digest=digest)
    await db.refresh(item)
    again = await _finalize(db, scope, item, client, digest=digest)
    assert first["status"] == "finalized" and again["status"] == "already_finalized"
    assert await db.scalar(select(func.count()).select_from(GithubMaintenanceEvent)) == 1
    with pytest.raises(ValueError, match="finalize_merged_replay_conflict"):
        await _finalize(db, scope, item, client, digest=digest, reason="A different reason for the same operation.")


async def _route(db, monkeypatch, client):
    """The maintenance router over one finalize-merged URL, with the PR read replaced by the fake client's pull."""
    from app.api.v1 import factory_maintenance
    from app.api.v1.router import router
    reads = []

    async def merged_pull(db_, scope_, item_):
        reads.append(1)
        return dict(client.pull, merge_commit_sha=MERGE_SHA)

    monkeypatch.setattr(factory_maintenance, "read_merged_pull", merged_pull)
    monkeypatch.setattr(settings, "operator_token", "synthetic-operator")
    app = FastAPI()
    app.include_router(router, prefix=settings.api_v1_prefix)

    async def database():
        yield db
    app.dependency_overrides[get_db] = database
    return app, reads


OPERATOR = {"X-Synth-City-Operator-Token": "synthetic-operator"}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_route_refuses_an_item_without_a_pr_before_any_read_or_write(db, monkeypatch):
    from app.services.github_client import github_client
    scope, item, _revision, _workspace, client = await _submitted(db, unacknowledged_amendment=True)
    token = AsyncMock(return_value="read-token")
    read = AsyncMock(return_value=dict(client.pull, merge_commit_sha=MERGE_SHA))
    monkeypatch.setattr(github_approval_service, "github_read_token", token)
    monkeypatch.setattr(github_client, "get_pull", read)
    monkeypatch.setattr(settings, "signin_required", True)  # this file is listed to run with sign-in off
    url = f"{settings.api_v1_prefix}/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/finalize-merged"
    finalize = {"expected_context_sha256": "a" * 64, "operation_id": "op-1", "reason": REASON}

    async def stored():
        rows = {t.name: (await db.execute(select(t))).all() for t in Base.metadata.sorted_tables}
        await db.commit()
        return rows

    with gated_app(async_sessionmaker(db.bind, expire_on_commit=False)) as app:
        async with admin(app, db) as caller:
            item.pr_number = None
            await db.commit()
            before = await stored()
            for body in ({"dry_run": True}, finalize):
                response = await caller.post(url, json=body)
                assert (response.status_code, response.json()["detail"]) == (409, "finalize_merged_pr_required")
            assert await stored() == before
            token.assert_not_awaited()
            read.assert_not_awaited()

            item.pr_number = 5
            await db.commit()
            preview = await caller.post(url, json={"dry_run": True})
            assert preview.status_code == 200
            done = await caller.post(url, json=finalize | {"expected_context_sha256": preview.json()["context_sha256"]})
            assert (done.status_code, done.json()["status"]) == (200, "finalized")


async def stopped_accepted_delivery(db, monkeypatch, tmp_path):
    from app.services.github_ci_watch_service import github_ci_watch_service
    from app.services.github_client import github_client
    from app.services.github_head_acceptance_service import record_head_review
    from tests.agent_teams.test_github_verification_service import _HoldClient
    from tests.agent_teams.test_head_acceptance import slot_member
    from tests.agent_teams.test_scope_amendments import (
        _make_healthy_attempt, amendment, approve_and_activate_revision, green_runs, submit_revision,
    )

    a = await _make_healthy_attempt(db, monkeypatch, tmp_path)
    monkeypatch.setattr(github_ci_watch_service, "_wake", AsyncMock(return_value=True))
    a.scope.merge_policy = "auto"
    a.scope.review_hold_label = "independent-review"
    a.scope.max_continuation_failed_heads = 1
    a.item.dispatch_base_ref = "origin/release/v4.1"
    a.item.delivery_policy = {"required_checks": [
        {"name": "required", "app_slug": "github-actions"},
    ]}
    await db.commit()
    monkeypatch.setattr(github_client, "get_recursive_tree", AsyncMock(return_value={}))
    revision, approval, _ = await github_approval_service.create_scope_amendment_request(
        db, a.item, a.scope, **amendment(a),
    )
    await approve_and_activate_revision(db, a, revision, approval)
    await github_verification_service.report_pr_opened(db, a.item, a.scope, 5, github_client)
    await submit_revision(db, a, revision)
    service_client = _HoldClient(pull=a.pull, check_runs=green_runs(a.head, ["required"], conclusion="failure"))
    service_client.issue["number"] = a.item.issue_number
    await _tick(db, a.scope, service_client, a.item, revision)
    assert a.item.escalation_reason == "continuation_budget_exhausted", (
        a.item.dispatch_status, a.item.status_note, revision.status, revision.failed_head_count,
    )
    assert revision.status == "exhausted" and revision.failed_head_count == 1

    reviewer_slot, reviewer = await slot_member(db, a.scope, role="verifier", name="Independent verifier")
    review_args = dict(dispatch_nonce=a.item.dispatch_nonce, head_sha=a.head, reviewer_member_id=reviewer.id,
                       summary="Independent exact head review", evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-11")
    review = await record_head_review(db, a.item, verdict="accepted", **review_args)
    return a, revision, service_client, review, review_args, reviewer_slot


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "code"), [
    ("accepted", None),
    ("no operator credential", "operator_token_required"),
    ("head moved", "revision_review_head_changed"),
    ("head moved during checks", "revision_review_head_changed"),
    ("stale verifier", "current_accepted_review_required"),
    ("review replaced during checks", "current_accepted_review_required"),
    ("red", "required_checks_not_successful"),
    ("missing", "required_checks_not_successful"),
    ("wrong app", "required_checks_not_successful"),
    ("wrong check head", "required_checks_not_successful"),
    ("operator HOLD during checks", "operator_hold"),
    ("draft", "accepted_delivery_pr_ineligible"),
    ("review hold", "accepted_delivery_pr_ineligible"),
    ("different base", "accepted_delivery_pr_ineligible"),
    ("human merge policy", "accepted_delivery_policy_blocked"),
    ("policy changed during checks", "accepted_delivery_context_changed"),
    ("no current Leader approval", "accepted_delivery_approval_required"),
    ("github declined", "accepted_delivery_merge_refused"),
])
async def test_operator_delivers_accepted_work_after_the_continuation_budget_is_spent(
    db, tmp_path, monkeypatch, case, code,
):
    from app.api.v1 import factory_maintenance
    from app.models.database import AgentTeamSlot, GithubMergeAttempt
    from app.services import github_accepted_delivery_service as accepted_delivery
    from app.services.github_head_acceptance_service import record_head_review
    from tests.agent_teams.test_scope_amendments import green_runs

    a, revision, service_client, review, review_args, reviewer_slot = await stopped_accepted_delivery(
        db, monkeypatch, tmp_path,
    )
    review_id = review.id
    service_client.check_runs = green_runs(a.head, ["required"])
    moved = "f" * 40
    if case == "head moved":
        service_client.pull["head"] = dict(service_client.pull["head"], sha=moved)
    elif case.endswith("during checks"):
        async def change_during_checks(owner, repo, ref):
            if case == "head moved during checks":
                service_client.pull["head"] = dict(service_client.pull["head"], sha=moved)
            elif case == "review replaced during checks":
                await record_head_review(db, a.item, verdict="changes_required", **review_args)
            elif case == "operator HOLD during checks":
                monkeypatch.setattr(accepted_delivery, "hold_code", lambda: "hold")
            else:
                a.item.delivery_policy = {"required_checks": [{"name": "replacement", "app_slug": "github-actions"}]}
                await db.commit()
            return service_client.check_runs
        service_client.list_check_runs_for_ref = change_during_checks
    elif case == "stale verifier":
        reviewer_slot.enabled = False
    elif case in ("red", "missing", "wrong app", "wrong check head"):
        overrides = {"red": {"conclusion": "failure"}, "wrong app": {"app": {"slug": "other"}},
                     "wrong check head": {"head_sha": moved}, "missing": {}}
        service_client.check_runs = green_runs(a.head, [] if case == "missing" else ["required"], **overrides[case])
    elif case == "draft":
        service_client.pull["draft"] = True
    elif case == "review hold":
        service_client.issue["labels"] = [{"name": "independent-review"}]
    elif case == "different base":
        service_client.pull["base"] = dict(service_client.pull["base"], ref="wrong-target")
    elif case == "human merge policy":
        a.scope.merge_policy = "human"
    elif case == "no current Leader approval":
        leader_slot = await db.get(AgentTeamSlot, a.leader.team_slot_id)
        leader_slot.enabled = False
    elif case == "github declined":
        service_client.merge_result = {"merged": False}
    await db.commit()

    app, _ = await _route(db, monkeypatch, service_client)
    monkeypatch.setattr(factory_maintenance, "github_client", service_client)
    url = f"/api/v1/agent-teams/presets/{a.scope.preset_id}/work-items/{a.item.id}/merge-accepted-delivery"
    body = {"expected_head_sha": a.head}
    headers = {} if case == "no operator credential" else OPERATOR
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(url, headers=headers, json=body)
        if code is None:
            assert response.status_code == 200 and response.json() == {"status": "merged", "pr_number": 5, "head_sha": a.head}
            repeated = await http.post(url, headers=OPERATOR, json=body)
            assert repeated.status_code == 409  # a completed merge cannot be sent again
        else:
            assert response.status_code == (401 if not headers else 409)
            assert response.json()["detail"] == code

    await db.refresh(a.item)
    await db.refresh(revision)
    await db.refresh(a.workspace)
    assert a.workspace.leased_item_id == a.item.id and revision.status == "exhausted" and revision.failed_head_count == 1
    assert service_client.merge_head_shas == ([a.head] if case in ("accepted", "github declined") else [])
    deliveries = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "accepted_delivery_merge"))).all()
    if code is None:
        assert a.item.dispatch_status == "merged" and a.item.auto_merged_at
        assert len(deliveries) == 1 and deliveries[0].actor_kind == "operator"
        assert deliveries[0].after_values["head_sha"] == a.head and deliveries[0].after_values["review_id"] == review_id
        assert await db.scalar(select(GithubMergeAttempt.status)) == "merged"
    else:
        assert a.item.dispatch_status == "escalated" and not deliveries


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("policy_name,merge_policy,refusal", [
    ("ACCEPTED_DELIVERY", "auto", "accepted_delivery_policy_blocked"),
    ("RECOVERY_MERGE_DIRECTOR", "human", None),
    ("RECOVERY_MERGE_SUPERVISOR", "auto", None),
    ("RECOVERY_MERGE_SUPERVISOR", "human", "recovery_merge_human_policy_supervisor"),
])
async def test_delivery_policies_with_autonomy_off(db, tmp_path, monkeypatch, policy_name, merge_policy, refusal):
    from app.services import github_accepted_delivery_service as delivery
    from app.services.github_approval_service import GithubApprovalError

    a, *_ = await stopped_accepted_delivery(db, monkeypatch, tmp_path)
    a.preset.autonomy_enabled = False
    a.scope.merge_policy = merge_policy
    await db.commit()
    policy = getattr(delivery, policy_name)
    if refusal is None:
        await delivery._check_authority(db, a.item, a.scope, policy=policy)
    else:
        with pytest.raises(GithubApprovalError, match=refusal):
            await delivery._check_authority(db, a.item, a.scope, policy=policy)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("condition,invalid,code", [
    ("hold", True, "operator_hold"),
    ("dispatch_status", "pending", "accepted_delivery_item_ineligible"),
    ("attempt_phase", "diagnostic", "accepted_delivery_item_ineligible"),
    ("issue_type", "design", "accepted_delivery_item_ineligible"),
    ("pr_number", None, "accepted_delivery_item_ineligible"),
    ("dispatch_nonce", None, "accepted_delivery_item_ineligible"),
    ("dispatch_head_ref", None, "accepted_delivery_item_ineligible"),
    ("dispatch_base_ref", None, "accepted_delivery_item_ineligible"),
    ("handoff_state", "offered", "accepted_delivery_item_ineligible"),
    ("scope", False, "recovery_merge_scope_disabled"),
    ("pause", "waiting", "observation_pause_active"),
    ("pause", "paused", "observation_pause_active"),
    ("approval", "pending", "pending_approval_blocks_settlement"),
    ("approval_gate", False, "accepted_delivery_approval_required"),
    ("cap", 1, "auto_merge_cap_reached"),
])
async def test_recovery_keeps_other_authority_checks(db, tmp_path, monkeypatch, condition, invalid, code):
    from datetime import timedelta
    from app.models.database import AgentTeamSlot, GithubOwnerObservationPause
    from app.services import github_accepted_delivery_service as delivery
    from app.services.github_approval_service import GithubApprovalError

    a, *_ = await stopped_accepted_delivery(db, monkeypatch, tmp_path)
    if condition == "hold":
        monkeypatch.setattr(delivery, "hold_code", lambda: "hold")
    elif condition == "scope":
        a.scope.enabled = invalid
    elif condition == "pause":
        db.add(GithubOwnerObservationPause(
            work_item_id=a.item.id, wait_key="synthetic-wait", authority_sha256="fixture",
            status=invalid, deadline=datetime.utcnow() + timedelta(minutes=5),
        ))
    elif condition == "approval":
        a.approval.status = invalid
    elif condition == "approval_gate":
        (await db.get(AgentTeamSlot, a.leader.team_slot_id)).enabled = invalid
    elif condition == "cap":
        a.scope.max_auto_merges_per_day = invalid
        await _item(db, a.scope, issue_number=2, dispatch_status="merged", auto_merged_at=datetime.utcnow())
    else:
        setattr(a.item, condition, invalid)
    with pytest.raises(GithubApprovalError, match=code):
        await delivery._check_authority(db, a.item, a.scope, policy=delivery.RECOVERY_MERGE_DIRECTOR)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_finalize_route_requires_the_operator_in_both_modes():
    for header in (None, 'wrong', 'synthetic-operator'):
        for dry_run in (True, False):
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _assert_the_finalize_route_requires_the_operator_in_both_modes(
                        db, monkeypatch, header, dry_run,
                    )


async def _assert_the_finalize_route_requires_the_operator_in_both_modes(db, monkeypatch, header, dry_run):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    app, reads = await _route(db, monkeypatch, client)
    digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    headers = {"X-Synth-City-Operator-Token": header} if header else {}
    body = {"dry_run": True} if dry_run else {"operation_id": "route-1", "expected_context_sha256": digest, "reason": REASON}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/finalize-merged",
                                   headers=headers, json=body)
    expected = 200 if header == "synthetic-operator" else 401
    assert response.status_code == expected
    if expected == 200:
        assert response.headers["cache-control"] == "no-store"
    await db.refresh(item)
    assert item.dispatch_status == ("merged" if expected == 200 and not dry_run else "verifying")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_dry_run_returns_evidence_and_the_digest_and_changes_and_consumes_nothing(db, monkeypatch):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    app, reads = await _route(db, monkeypatch, client)
    url = f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/finalize-merged"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        preview = await http.post(url, headers=OPERATOR, json={"dry_run": True})
        assert preview.status_code == 200
        evidence = preview.json()
        assert evidence["merged_head_sha"] == "sha" and evidence["merge_commit_sha"] == MERGE_SHA
        await db.refresh(item); await db.refresh(revision)
        assert (item.dispatch_status, revision.status) == ("verifying", "submitted")  # nothing settled
        assert await db.scalar(select(func.count()).select_from(GithubMaintenanceEvent)) == 0  # no event recorded
        assert workspace.leased_item_id == item.id  # no lease released
        # the operation id is still unused: the same id now finalizes with the digest the preview returned
        real = await http.post(url, headers=OPERATOR, json={
            "operation_id": "same-id", "expected_context_sha256": evidence["context_sha256"], "reason": REASON})
        assert real.status_code == 200 and real.json()["status"] == "finalized"
    await db.refresh(item)
    assert item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_real_finalize_missing_a_value_is_refused_before_any_read_or_mutation():
    for missing in ('operation_id', 'expected_context_sha256', 'reason'):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _assert_a_real_finalize_missing_a_value_is_refused_before_any_read_or_mutation(
                    db, monkeypatch, missing,
                )


async def _assert_a_real_finalize_missing_a_value_is_refused_before_any_read_or_mutation(db, monkeypatch, missing):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    app, reads = await _route(db, monkeypatch, client)
    body = {"operation_id": "op-9", "expected_context_sha256": "a" * 64, "reason": REASON}
    del body[missing]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/finalize-merged",
                                   headers=OPERATOR, json=body)
    assert response.status_code == 422
    assert reads == []  # not even the PR was read
    await db.refresh(item)
    assert item.dispatch_status == "verifying"
    assert await db.scalar(select(func.count()).select_from(GithubMaintenanceEvent)) == 0


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_route_reports_a_stale_digest_as_a_plain_409_code(db, monkeypatch):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    app, reads = await _route(db, monkeypatch, client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.post(f"/api/v1/agent-teams/presets/{scope.preset_id}/work-items/{item.id}/finalize-merged",
                                   headers=OPERATOR, json={"operation_id": "op-5", "expected_context_sha256": "b" * 64,
                                                           "reason": REASON})
    assert response.status_code == 409 and response.json()["detail"] == "finalize_merged_context_changed"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_finalize_refuses_when_only_the_second_read_differs(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=True)
    digest = (await finalize_merged_preview(db, item, scope, _reader(client)))["context_sha256"]
    reads = []

    async def changes_on_the_second_read():
        reads.append(1)
        head = "sha" if len(reads) == 1 else "pushed-after-the-first-read"
        return dict(client.pull, head=dict(client.pull["head"], sha=head), merge_commit_sha=MERGE_SHA)

    with pytest.raises(ValueError, match="finalize_merged_context_changed"):
        await finalize_merged_item(db, item, scope, changes_on_the_second_read, expected_context_sha256=digest,
                                   operation_id="op-3", reason=REASON)
    assert len(reads) == 2
    await db.refresh(item)
    assert item.dispatch_status == "verifying"


# ---- #1078: a dispatched item whose PR merged while its revision was still active ----

async def _dispatched_active(db, *, pull_head="accepted-head", accepted=True, pull=None, client_class=_Client):
    """A dispatched item on an active implementation revision (no submitted head) and a PR that GitHub reports as given."""
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="dispatched", pr_number=5, owner_slot_id=slot.id,
                       dispatch_nonce="attempt-1", active_scope_revision=1, attempt_phase="implementation",
                       ack_received_at=datetime.utcnow())
    revision, _workspace = await _implementation_revision(db, scope, item, slot, member, status="active")
    if accepted:
        db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce="attempt-1", pr_number=5, head_sha=pull_head,
                                scope_revision=1, reviewer_member_id=1, verdict="accepted", summary="ok",
                                evidence_url="https://github.com/o/r/pull/5#pullrequestreview-1"))
        await db.commit()
    client = client_class()
    client.pull.update(pull or MERGED)
    client.pull["head"] = dict(client.pull["head"], sha=pull_head)
    return scope, item, revision, client


async def _settlements(db):
    return (await db.execute(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "merged_settlement"))
            ).scalars().all()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("fail_after_claim", [False, True], ids=["final-read", "after-claim"])
async def test_merged_revision_failure_after_rollback_stays_local(db, monkeypatch, caplog, fail_after_claim):
    scope, failing, revision, client = await _dispatched_active(db)
    healthy = await _item(db, scope, issue_number=2, pr_number=6, dispatch_status="verifying",
                          dispatch_head_ref="deck/slot-1/issue-2/attempt")
    await db.commit()
    failing_id, healthy_id = failing.id, healthy.id
    revision_id = revision.id
    original_title = healthy.issue_title
    healthy_pull = dict(client.pull, number=6, head=dict(client.pull["head"], ref=healthy.dispatch_head_ref))
    settle = github_verification_service._settle_merged_revision
    read_count = 0
    failure = (RuntimeError("failed after claiming the revision") if fail_after_claim
               else httpx.ReadError("failed to confirm the merged PR"))

    async def settle_after_rollback(session, poll_scope, item, *args, **kwargs):
        if item.id == failing_id:
            await session.rollback()  # expires both the item and the scope
            await session.execute(
                update(GithubWorkItem)
                .where(GithubWorkItem.id == healthy_id)
                .values(issue_title="staged change")
                .execution_options(synchronize_session=False)
            )
        await settle(session, poll_scope, item, *args, **kwargs)

    async def get_pull(_owner, _repo, number):
        nonlocal read_count
        if number != 5:
            return healthy_pull
        read_count += 1
        if read_count == 2 and not fail_after_claim:
            raise failure
        return dict(client.pull)

    async def record_revision_outcome(_session, _item, claimed_revision, status, *, source):
        assert claimed_revision.status == status == "completed"
        raise failure

    monkeypatch.setattr(github_verification_service, "_settle_merged_revision", settle_after_rollback)
    monkeypatch.setattr(client, "get_pull", get_pull)
    if fail_after_claim:
        monkeypatch.setattr(github_verification_service, "_record_revision_outcome", record_revision_outcome)
    with caplog.at_level(logging.WARNING):
        await github_verification_service.process_scope(db, scope, client=client)
        await db.commit()

    assert read_count == 2
    async with AsyncSession(db.bind) as check_db:
        assert (await check_db.get(GithubWorkItem, failing_id)).dispatch_status == "dispatched"
        assert (await check_db.get(GithubAttemptScopeRevision, revision_id)).status == "active"
        observed = await check_db.get(GithubWorkItem, healthy_id)
        assert observed.dispatch_status == "merged"
        assert observed.issue_title == (original_title if fail_after_claim else "staged change")
    failures = [r for r in caplog.records if r.getMessage().startswith("Merged-PR check failed for work item")]
    assert len(failures) == 1
    assert failures[0].args == (failing_id,)
    assert failures[0].exc_info[1] is failure


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_dispatched_item_merged_at_an_accepted_head_settles_with_its_active_revision(db):
    scope, item, revision, client = await _dispatched_active(db)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged"
    assert revision.status == "completed" and revision.completed_at is not None
    events = await _settlements(db)
    assert [(e.item_id, e.revision_id, e.sanitized_reason) for e in events] == [
        (item.id, revision.id, "pr_merged_with_active_revision")]
    await _tick(db, scope, client, item, revision)  # a later poll records nothing more
    assert len(await _settlements(db)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_dispatched_item_merged_at_an_unaccepted_head_escalates_for_the_operator(db):
    scope, item, revision, client = await _dispatched_active(db, pull_head="unreviewed-head", accepted=False)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "escalated" and item.escalation_reason == "continuation_invalid_state"
    assert "unreviewed-head" in item.status_note and "no merge was recorded" in item.status_note
    assert revision.status == "superseded"
    assert await _settlements(db) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_lost_fence_while_the_merge_is_read_again_changes_nothing(db):
    class _ChangingClient(_Client):
        reads = 0

        async def get_pull(self, owner, repo, number):
            self.reads += 1
            if self.reads == 2:  # the settlement's final read: the revision changes meanwhile
                await db.execute(update(GithubAttemptScopeRevision).values(summary="changed meanwhile"))
                await db.commit()
            return await super().get_pull(owner, repo, number)

    scope, item, revision, client = await _dispatched_active(db, client_class=_ChangingClient)
    await _tick(db, scope, client, item, revision)
    assert client.reads >= 2
    assert item.dispatch_status == "dispatched" and revision.status == "active"
    assert await _settlements(db) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_dispatched_item_with_an_open_pr_is_left_as_it_is(db):
    scope, item, revision, client = await _dispatched_active(db, pull=dict(state="open", merged=False, merged_at=None))
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "dispatched" and revision.status == "active"
    assert await _settlements(db) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_submitted_settlement_records_the_shared_reason_once(db):
    scope, item, revision, workspace, client = await _submitted(db, unacknowledged_amendment=False)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged"
    assert [e.sanitized_reason for e in await _settlements(db)] == ["pr_merged_with_submitted_revision"]


# ---- #1079: an escalated item whose PR merged while its revision was not submitted ----

HEAD = "a" * 40  # the merged head in _escalated_merge_fixture


async def _escalated_with(db, status, *, submitted=HEAD, accepted=None):
    """An escalated item on revision 1 in the given status, whose PR merged at HEAD."""
    scope, item, workspace, client = await _escalated_merge_fixture(db)
    slot, owner = await _owner(db, scope)
    item.owner_slot_id = slot.id
    item.active_scope_revision = 1
    workspace.leased_item_id = None
    workspace.lease_token = None
    await db.commit()
    revision, _workspace = await _implementation_revision(db, scope, item, slot, owner, status="submitted")
    revision.status = status
    revision.submitted_head_sha = submitted
    # a live owner lease, so a closed PR would reach the supersede path if it applied to this revision
    revision.expected_lease_token_hash = github_approval_service.lease_token_hash(_workspace.lease_token)
    if accepted:
        db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce=item.dispatch_nonce, pr_number=5,
                                head_sha=accepted, scope_revision=1, reviewer_member_id=1, verdict="accepted",
                                summary="ok", evidence_url="https://github.com/o/r/pull/5#pullrequestreview-1"))
    await db.commit()
    return scope, item, revision, client


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["submitted_head", "accepted_head"])
@pytest.mark.parametrize("status", ["exhausted", "active", "submitted"])
async def test_an_escalated_item_whose_pr_merged_settles_whatever_its_revision_state(db, status, authority):
    submitted, accepted = (HEAD, None) if authority == "submitted_head" else (None, HEAD)
    scope, item, revision, client = await _escalated_with(db, status, submitted=submitted, accepted=accepted)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged" and item.escalation_reason is None
    if status == "exhausted":  # Q2: an exhausted revision stays exhausted
        assert revision.status == "exhausted" and revision.completed_at is None
    else:
        assert revision.status == "completed" and revision.completed_at is not None
    events = await _settlements(db)
    assert [(e.item_id, e.revision_id, e.sanitized_reason) for e in events] == [
        (item.id, revision.id, f"pr_merged_while_escalated_with_{status}_revision")]
    await _tick(db, scope, client, item, revision)
    assert len(await _settlements(db)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_escalated_item_without_a_revision_records_the_shared_reason(db):
    scope, item, _workspace, client = await _escalated_merge_fixture(db)
    await _tick(db, scope, client, item)
    assert item.dispatch_status == "merged"
    assert [(e.revision_id, e.sanitized_reason) for e in await _settlements(db)] == [
        (None, "pr_merged_while_escalated")]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_escalated_merge_is_still_refused_without_authority_or_on_a_changed_context():
    for case in (
        'unauthorized_head',
        'pending_approval',
        'handoff',
        'closed_active',
        'closed_exhausted',
        'lost_fence',
    ):
        async with _database() as db:
            await _assert_an_escalated_merge_is_still_refused_without_authority_or_on_a_changed_context(
                db, case,
            )


async def _assert_an_escalated_merge_is_still_refused_without_authority_or_on_a_changed_context(db, case):
    status = "active" if case == "closed_active" else "exhausted"
    submitted = "c" * 40 if case == "unauthorized_head" else HEAD  # Q1: nobody submitted or accepted HEAD
    scope, item, revision, client = await _escalated_with(db, status, submitted=submitted)
    if case == "pending_approval":
        _, owner = await _owner(db, scope)
        leader = MailTeamMember(identity_key="pending-leader-1079", repo_id="r", repo_path="/tmp/r", repo_name="r",
                                display_name="Leader", participant_kind="external")
        db.add(leader)
        await db.flush()
        db.add(GithubApprovalRequest(work_item_id=item.id, dispatch_nonce=item.dispatch_nonce, approval_round=1,
                                     owner_member_id=owner.id, leader_member_id=leader.id, status="pending",
                                     request_kind="continuation", request_fingerprint="pending-1079"))
    elif case == "handoff":
        item.handoff_state = "requested"
    elif case in {"closed_active", "closed_exhausted"}:  # only a submitted revision is superseded by a closed PR
        client.pull.update(merged=False, merged_at=None, state="closed")
    elif case == "lost_fence":
        original = client.get_pull

        async def changed_meanwhile(*args):
            await db.execute(update(GithubAttemptScopeRevision).values(summary="changed meanwhile"))
            await db.commit()
            return await original(*args)
        client.get_pull = changed_meanwhile
    await db.commit()
    item_before, revision_before = _row_values(item), _row_values(revision)
    await _tick(db, scope, client, item, revision)
    if case == "lost_fence":
        revision_before["summary"] = "changed meanwhile"
    assert _row_values(item) == item_before
    assert _row_values(revision) == revision_before
    assert await _settlements(db) == []


# ---- #1080: a verifying item on a completed revision that is not a positive settlement ----

async def _verifying_completed(db, *, submitted=None, completed=True, accepted=None, pull_head="accepted-head",
                               pull=None):
    """A verifying item whose current revision is completed but fails the settled shape, so the poll skips it."""
    scope = await _scope(db)
    slot, member = await _owner(db, scope)
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
                       dispatch_nonce="attempt-1", active_scope_revision=1, attempt_phase="implementation",
                       ack_received_at=datetime.utcnow())
    revision, _workspace = await _implementation_revision(db, scope, item, slot, member, status="submitted")
    revision.status = "completed"
    revision.submitted_head_sha = submitted
    revision.completed_at = datetime(2026, 11, 16, 9, 30) if completed else None
    if accepted:
        db.add(GithubHeadReview(work_item_id=item.id, dispatch_nonce="attempt-1", pr_number=5, head_sha=accepted,
                                scope_revision=1, reviewer_member_id=1, verdict="accepted", summary="ok",
                                evidence_url="https://github.com/o/r/pull/5#pullrequestreview-1"))
    await db.commit()
    client = _Client()
    client.pull.update(pull or MERGED)
    client.pull["head"] = dict(client.pull["head"], sha=pull_head)
    return scope, item, revision, client


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_skipped_verifying_item_on_a_completed_revision_settles_its_merge():
    for shape in ('no_submitted_head', 'no_completed_time'):
        async with _database() as db:
            await _assert_a_skipped_verifying_item_on_a_completed_revision_settles_its_merge(db, shape)


async def _assert_a_skipped_verifying_item_on_a_completed_revision_settles_its_merge(db, shape):
    if shape == "no_submitted_head":  # authorized by an accepted review
        scope, item, revision, client = await _verifying_completed(db, accepted="accepted-head")
    else:  # authorized by its own submitted head
        scope, item, revision, client = await _verifying_completed(db, submitted="sha", completed=False, pull_head="sha")
    completed_at = revision.completed_at
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "merged"
    assert revision.status == "completed" and revision.completed_at == completed_at  # its history is kept (Q2)
    assert [(e.item_id, e.sanitized_reason) for e in await _settlements(db)] == [
        (item.id, "pr_merged_with_completed_revision")]
    assert item.id not in github_verification_service.skipped_item_ids


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_skipped_verifying_item_merged_at_an_unauthorized_head_escalates_for_the_operator(db):
    scope, item, revision, client = await _verifying_completed(db, pull_head="unreviewed-head")
    revision_before = _row_values(revision)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "escalated" and item.escalation_reason == "continuation_invalid_state"
    assert "no merge was recorded" in item.status_note
    assert _row_values(revision) == revision_before
    assert await _settlements(db) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_skipped_verifying_item_with_an_open_pr_is_still_skipped(db):
    scope, item, revision, client = await _verifying_completed(
        db, accepted="accepted-head", pull=dict(state="open", merged=False, merged_at=None))
    revision_before = _row_values(revision)
    await _tick(db, scope, client, item, revision)
    assert item.dispatch_status == "verifying" and _row_values(revision) == revision_before
    assert item.id in github_verification_service.skipped_item_ids  # still a stuck item for #941
    assert await _settlements(db) == []


# --- #2686: only a merge that GitHub confirmed is a delivery, and its record keeps the merge commit ---------------

TEST_MERGE = "7" * 40  # GitHub's test merge of an open pull request
WITH_COMMIT = dict(MERGED, merge_commit_sha=MERGE_SHA)


async def _delivered(db):
    """The call site and the commit of every recorded delivery."""
    rows = (await db.scalars(select(FactoryAuditEvent).where(FactoryAuditEvent.delivery_outcome == "delivered"))).all()
    return [(row.source, row.context_snapshot.get("merge_commit_sha")) for row in rows]


async def _reconcile_pulls(db, monkeypatch, **pull):
    from app.services.github_app_auth_service import github_app_auth_service
    from tests.agent_teams.test_github_verification_service import _attempt_pull, _pr_ready_item, _PrReadyClient

    monkeypatch.setattr(settings, "github_app_bot_login", "deck[bot]")
    monkeypatch.setattr(github_app_auth_service, "require_configuration", lambda **_kwargs: None)
    monkeypatch.setattr(github_app_auth_service, "mint_repository_token", AsyncMock(return_value="fake"))
    scope, _, item = await _pr_ready_item(db)
    client = _PrReadyClient(scope, item, pulls=[[{**_attempt_pull(scope, item, 33), **pull}]])
    await github_verification_service.report_pr_ready(db, item, scope, item.dispatch_head_ref, "lease", client)


async def _automatic(db, monkeypatch):
    from tests.agent_teams.test_merge_attempts import _enable_ordinary_merge, _ordinary

    _enable_ordinary_merge(monkeypatch)
    scope, item, client = await _ordinary(db)
    client.pull["merge_commit_sha"] = TEST_MERGE
    client.merge_result = {"merged": True, "sha": MERGE_SHA}
    return scope, item, client


async def _accepted(db, monkeypatch, tmp_path):
    from app.services import factory_audit_service as audit
    from app.services.github_accepted_delivery_service import merge_accepted_delivery
    from tests.agent_teams.test_scope_amendments import green_runs

    a, _, client, *_ = await stopped_accepted_delivery(db, monkeypatch, tmp_path)
    client.check_runs = green_runs(a.head, ["required"])
    client.pull["merge_commit_sha"] = TEST_MERGE
    client.merge_result = {"merged": True, "sha": MERGE_SHA}

    async def deliver():
        await merge_accepted_delivery(
            db, a.item, a.scope, client, head=a.head, actor=audit.derive_actor(actor_kind="operator"))
    return a.item, client, deliver


async def _polled(db, path):
    """A pull request that somebody else merged, read by the poll in the state each path starts from."""
    from tests.agent_teams.test_github_verification_service import _diagnostic_revision

    if path == "_reconcile_escalated_merge":
        scope, _, _, client = await _escalated_merge_fixture(db)
    elif path == "_verify_item.settled":
        scope, _, _, _, client = await _submitted(db, unacknowledged_amendment=False)
    else:
        scope, client = await _scope(db), _Client(pull={"number": 5, "merged": True, "head": {"sha": "a" * 40}})
        slot, member = await _owner(db, scope)
        diagnostic = path == "_observe_diagnostic_checks"
        item = await _item(
            db, scope, pr_number=5, owner_slot_id=slot.id, dispatch_nonce="attempt-1", ack_received_at=datetime.utcnow(),
            active_scope_revision=int(diagnostic), attempt_phase="diagnostic" if diagnostic else "implementation",
            dispatch_status={"_verify_item": "verifying", "_process_review_item": "ready_for_review"}.get(path, "dispatched"))
        if diagnostic:
            await _diagnostic_revision(db, scope, item, slot, member)
        await db.commit()
    client.pull.update(WITH_COMMIT)
    if path == "_record_selected_pull":
        await github_verification_service.report_pr_opened(db, item, scope, 5, client)
    else:
        await github_verification_service.process_scope(db, scope, client=client)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "commit"), [
    ("_reconcile_attempt_pulls", MERGE_SHA),
    ("_reconcile_attempt_pulls.list", None),  # GitHub's list answer has no `merged`: it proves no commit
    ("_record_selected_pull", MERGE_SHA),
    ("_reconcile_escalated_merge", MERGE_SHA),
    ("_verify_item.settled", MERGE_SHA),
    ("_observe_diagnostic_checks", MERGE_SHA),
    ("_verify_item", MERGE_SHA),
    ("_process_review_item", MERGE_SHA),
    ("_process_review_item.auto_merge", MERGE_SHA),
    ("accepted_delivery", MERGE_SHA),
    ("finalize_merged_item", MERGE_SHA),
])
async def test_each_merge_path_records_its_commit(db, monkeypatch, tmp_path, path, commit):
    """The recovery merge and the watcher have their cases in test_recovery_merge and test_pull_request_facts."""
    if path == "_reconcile_attempt_pulls":
        await _reconcile_pulls(db, monkeypatch, **WITH_COMMIT)
    elif path == "_reconcile_attempt_pulls.list":
        await _reconcile_pulls(db, monkeypatch, **{key: value for key, value in WITH_COMMIT.items() if key != "merged"})
    elif path == "_process_review_item.auto_merge":
        scope, _, client = await _automatic(db, monkeypatch)
        await github_verification_service.process_scope(db, scope, client=client)
    elif path == "accepted_delivery":
        _, _, deliver = await _accepted(db, monkeypatch, tmp_path)
        await deliver()
    elif path == "finalize_merged_item":
        scope, item, _, _, client = await _submitted(db, unacknowledged_amendment=True)
        await _finalize(db, scope, item, client)
    else:
        await _polled(db, path)
    ((source, recorded),) = await _delivered(db)
    call_site = path.removesuffix(".list").removesuffix(".settled")
    assert source.endswith(call_site) or call_site == "accepted_delivery"
    assert recorded == commit


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{}, {"merged": False}, {"merged": None}], ids=["missing", "false", "null"])
@pytest.mark.parametrize("path", ["automatic", "accepted"])
async def test_success_answer_without_merged_true_is_no_delivery(db, monkeypatch, tmp_path, path, answer):
    from app.models.database import GithubMergeAttempt
    from app.services.github_approval_service import GithubApprovalError
    from app.services.github_client import GithubClient, GithubClientResponseError

    def github(request):
        assert request.method == "PUT" and request.url.path.endswith("/merge")
        return httpx.Response(200, json={"sha": MERGE_SHA, **answer})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as http:
        merge_pull = GithubClient(http=http, token="fake").merge_pull
        if path == "automatic":
            scope, item, client = await _automatic(db, monkeypatch)
            client.merge_pull = merge_pull
            await github_verification_service.process_scope(db, scope, client=client)  # the poll goes on
            before, outcome = "ready_for_review", "uncertain"
        else:
            item, client, deliver = await _accepted(db, monkeypatch, tmp_path)
            client.merge_pull = merge_pull
            declined = answer.get("merged") is False
            with pytest.raises(GithubApprovalError if declined else GithubClientResponseError) as refused:
                await deliver()
            if declined:
                assert refused.value.detail == "accepted_delivery_merge_refused"
            before, outcome = "escalated", "refused" if declined else "uncertain"
    await db.refresh(item)
    assert item.dispatch_status == before and item.auto_merged_at is None and await _delivered(db) == []
    assert (await db.scalars(select(GithubMergeAttempt.status))).all() == [outcome]
    if path == "automatic":  # the next poll reads the pull request and finds the merge
        client.pull.update(WITH_COMMIT)
        await github_verification_service.process_scope(db, scope, client=client)
        assert await _delivered(db) == [("github_verification_service._process_review_item", MERGE_SHA)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "ours"), [
    ({"merged": False}, 5), ({"merged_at": None}, 5), ({"number": 6}, 5), ({"base": {"repo": {"full_name": "o/fork"}}}, 5),
    ({"number": True}, 1), ({"number": 1.0}, 1), ({"number": 1}, True), ({"number": 1}, 1.0), ({"number": -1}, -1),
], ids=["not merged", "no merge time", "another pull", "another repository",
        "boolean", "float", "our boolean", "our float", "negative"])
async def test_test_merge_commit_is_not_recorded(db, change, ours):
    from app.services import factory_audit_service as audit

    item = await _item(db, await _scope(db), dispatch_status="verifying", pr_number=5)
    pull = {**_Client().pull, **WITH_COMMIT, **change}
    await audit.record_merged_delivery(db, item, pull, source="commit-test", verified_pr_number=ours)
    assert await _delivered(db) == [("commit-test", None)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [MERGE_SHA, "c" * 39, "C" * 40, 7, False, None],
                         ids=["valid", "short", "upper case", "integer", "false", "null"])
async def test_every_delivery_writer_stores_a_commit_id_or_nothing(db, commit):
    from app.services import factory_audit_service as audit

    item = await _item(db, await _scope(db), dispatch_status="verifying", pr_number=5)
    fact = await audit.record_delivery_fact(
        db, item_id=item.id, delivery_outcome="delivered", completion_kind="merged_code",
        fact_source="github_pull_request_merged", fact_time=None, snapshot={"merge_commit_sha": commit})
    kept = {key: value for key, value in fact.context_snapshot.items() if key == "merge_commit_sha"}
    assert kept == ({"merge_commit_sha": MERGE_SHA} if commit == MERGE_SHA else {})


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_replayed_delivery_with_a_commit_matches_the_first_record(db):
    from app.services import factory_audit_service as audit

    item = await _item(db, await _scope(db), dispatch_status="verifying", pr_number=5)
    first = await audit.record_merged_delivery(db, item, {"number": 5}, source="replay-test")
    await db.commit()
    again = await audit.record_merged_delivery(
        db, item, {"number": 5}, source="replay-test", confirmed_merge_sha=MERGE_SHA)
    assert again.id == first.id and await _delivered(db) == [("replay-test", None)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["squash", "rebase"])
async def test_squash_and_rebase_record_the_commit_on_the_branch(db, method):
    """Neither method puts the pull request's head on the branch: the record keeps both, each in its own field."""
    scope, _, _, _, client = await _submitted(db, unacknowledged_amendment=False)
    on_the_branch = {"squash": "5" * 40, "rebase": "6" * 40}[method]
    client.pull.update(merge_commit_sha=on_the_branch)
    await github_verification_service.process_scope(db, scope, client=client)
    snapshot = await db.scalar(select(FactoryAuditEvent.context_snapshot).where(
        FactoryAuditEvent.delivery_outcome == "delivered"))
    assert (snapshot["merge_commit_sha"], snapshot["artifact_version"]) == (on_the_branch, "sha")
