"""Review limits use distinct exact heads and preserve decision authority."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.database import AgentTeamPreset, FactoryAuditEvent, MailMessage
from app.services.github_approval_service import github_approval_service
from app.services.github_client import github_client
from app.services.github_head_acceptance_service import gate_note
from app.services.github_review_round_service import REVIEW_LIMIT, ReviewRoundDecision, decide, round_evidence
from mcp_shim.work_remaining_protocol import public_generation
from tests.agent_teams.test_head_acceptance import HEAD_A, HEAD_B, make_case, slot_member
from tests.agent_teams.test_github_verification_service import db  # noqa: F401

HEAD_C = "c" * 40
PR_LINK = "https://github.com/o/r/pull/5#pullrequestreview-"
ACTOR = {"actor_kind": "operator"}


async def review_case(db, monkeypatch, limit):
    case = await make_case(db, monkeypatch, dispatch_head_ref="feature", dispatch_base_ref="main")
    case.scope.max_review_rounds = limit
    case.client.pull["head"].update(ref="feature", repo={"full_name": "o/r"})
    case.client.pull["base"] = {"ref": "main"}
    monkeypatch.setattr(github_approval_service, "github_read_token", AsyncMock(return_value=None))
    await db.commit()
    return case


@pytest.mark.asyncio
async def test_exact_head_round_warning_and_stop_keep_retry_and_branch(db, monkeypatch):
    case = await review_case(db, monkeypatch, 2)
    leader_slot, leader = await slot_member(db, case.scope, role="leader", name="L1")
    preset = await db.get(AgentTeamPreset, case.scope.preset_id)
    preset.leader_slot_id = leader_slot.id
    _, reviewer = await slot_member(db, case.scope, role="verifier", name="V2")
    case.item.retry_count = 1
    await db.commit()

    case.client.pull.update(additions=20, deletions=5)
    first = await case.record(HEAD_A, "changes_required", cause="acceptance not met")
    assert (await case.record(HEAD_A, "changes_required", cause="acceptance not met")).id == first.id
    await case.record(HEAD_A, "changes_required", member=reviewer, evidence_url=PR_LINK + "78")
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required", evidence_url=PR_LINK + "79")
    assert case.item.dispatch_status == "ready_for_review"

    case.move_head(HEAD_C)
    case.client.pull.update(additions=45, deletions=2)
    await case.record(HEAD_C, "changes_required", cause="code added in review", evidence_url=PR_LINK + "80")
    assert case.item.dispatch_status == "escalated"
    assert case.item.escalation_reason == REVIEW_LIMIT
    assert case.item.retry_count == 1
    assert case.item.dispatch_head_ref == "feature"
    assert case.item.pr_number == 5

    evidence = round_evidence(case.item)
    assert [row["head_sha"] for row in evidence["rounds"]] == [HEAD_A, HEAD_B, HEAD_C]
    assert len(evidence["rounds"][0]["findings"]) == 2
    assert evidence["rounds"][0]["findings"][0]["scope"] == "acceptance"
    assert evidence["rounds"][-1]["findings"][0]["scope"] == "review_added_code"
    assert evidence["rounds"][-1]["findings"][0]["cause"] == "code added in review"
    assert "security" not in evidence["rounds"][-1]["findings"][0]
    assert evidence["growth_changed_lines"] == 22
    notices = (await db.scalars(select(MailMessage).where(
        MailMessage.recipient_member_id == leader.id,
    ).order_by(MailMessage.id))).all()
    assert [notice.payload["kind"] for notice in notices] == ["review_round_warning", REVIEW_LIMIT]

    await case.record(HEAD_C, "changes_required", member=reviewer, evidence_url=PR_LINK + "81")
    assert round_evidence(case.item)["round_count"] == 3
    assert len(round_evidence(case.item)["rounds"][-1]["findings"]) == 2
    await case.record(HEAD_C)
    assert await gate_note(db, case.scope, case.item, HEAD_C) == (
        "Review round limit exceeded; an operator decision is required."
    )


@pytest.mark.asyncio
async def test_additional_rounds_record_actor_reason_and_do_not_replay(db, monkeypatch):
    case = await review_case(db, monkeypatch, 1)
    await case.record(HEAD_A, "changes_required")
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required")
    decision = ReviewRoundDecision(
        operation_id="allow-a-round", expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce),
        expected_head_sha=HEAD_B, outcome="allow_more", additional_rounds=1, reason="Complete the compatible correction",
    )
    stale = decision.model_copy(update={"expected_head_sha": HEAD_A})
    with pytest.raises(ValueError, match="review_round_context_changed"):
        await decide(db, case.item, case.scope, stale, actor=ACTOR)
    assert (await decide(db, case.item, case.scope, decision, actor=ACTOR))["status"] == "decided"
    assert (await decide(db, case.item, case.scope, decision, actor=ACTOR))["status"] == "already_decided"
    assert case.item.dispatch_status == "ready_for_review"
    assert case.item.review_round_state["extended_limit"] == 3
    assert await gate_note(db, case.scope, case.item, HEAD_B) is not None
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "review_round_decision"))
    assert event.actor_kind == "operator"
    assert event.sanitized_reason == decision.reason
    assert event.after_values["additional_rounds"] == 1
    notices = (await db.scalars(select(MailMessage).where(
        MailMessage.payload["kind"].as_string() == "review_round_decision"))).all()
    assert len(notices) == 1 and "one round away" in notices[0].body_markdown

    case.move_head(HEAD_C)
    await case.record(HEAD_C, "changes_required")
    assert case.item.dispatch_status == "ready_for_review"
    next_head = "d" * 40
    case.move_head(next_head)
    await case.record(next_head, "changes_required")
    assert case.item.escalation_reason == REVIEW_LIMIT
    assert round_evidence(case.item)["round_count"] == 4


@pytest.mark.asyncio
async def test_unset_scope_keeps_existing_review_loop(db, monkeypatch):
    case = await review_case(db, monkeypatch, None)
    for head in (HEAD_A, HEAD_B, HEAD_C, "d" * 40, "e" * 40):
        case.move_head(head)
        await case.record(head, "changes_required")
    assert case.item.dispatch_status == "ready_for_review"
    assert case.item.review_round_state is None


@pytest.mark.asyncio
async def test_head_changed_after_review_stop_requires_current_head(db, monkeypatch):
    case = await review_case(db, monkeypatch, 1)
    await case.record(HEAD_A, "changes_required")
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required")
    request = ReviewRoundDecision(
        operation_id="next-round", expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce),
        expected_head_sha=HEAD_B, outcome="allow_more", additional_rounds=1, reason="Allow one more review",
    )
    case.move_head(HEAD_C)
    with pytest.raises(ValueError, match="review_round_context_changed"):
        await decide(db, case.item, case.scope, request, actor=ACTOR)
    current = request.model_copy(update={"expected_head_sha": HEAD_C})
    assert (await decide(db, case.item, case.scope, current, actor=ACTOR))["status"] == "decided"
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "review_round_decision"))
    assert event.after_values["stop_head_sha"] == HEAD_B and event.after_values["head_sha"] == HEAD_C
    assert await gate_note(db, case.scope, case.item, HEAD_C) is not None


@pytest.mark.asyncio
async def test_end_review_stop_requires_current_head_and_records_terminal_outcome(db, monkeypatch):
    from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item

    case = await review_case(db, monkeypatch, 1)
    await case.record(HEAD_A, "changes_required")
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required")
    request = EndStoppedItemRequest(
        operation_id="end-review", expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce),
        expected_scope_revision=0, expected_head_sha=HEAD_B, outcome="ended", reason="End the reviewed attempt",
    )
    case.move_head(HEAD_C)
    with pytest.raises(ValueError, match="review_round_context_changed"):
        await end_stopped_item(db, case.item, case.scope, request, actor=ACTOR)
    request = request.model_copy(update={"expected_head_sha": HEAD_C})
    result = await end_stopped_item(db, case.item, case.scope, request, actor=ACTOR)
    assert result["status"] == "ended"
    assert case.item.dispatch_status == "cancelled"
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "stopped_work_item_ended"))
    assert event.after_values["head_sha"] == HEAD_C and event.after_values["stop_head_sha"] == HEAD_B
    assert event.after_values["outcome"] == "ended"
    assert (await end_stopped_item(db, case.item, case.scope, request, actor=ACTOR))["status"] == "already_ended"
    notices = (await db.scalars(select(MailMessage).where(
        MailMessage.payload["kind"].as_string() == "review_round_decision"))).all()
    assert len(notices) == 1


@pytest.mark.asyncio
async def test_stale_second_decision_does_not_extend_the_round_budget(db, monkeypatch, tmp_path):
    from app.models.database import GithubWorkItem, TeamGithubScope
    from tests.agent_teams.test_scope_amendments import _amendment_database
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with _amendment_database(tmp_path, "concurrent") as writer:
        case = await review_case(writer, monkeypatch, 1)
        await case.record(HEAD_A, "changes_required")
        case.move_head(HEAD_B)
        await case.record(HEAD_B, "changes_required")
        decision = ReviewRoundDecision(
            operation_id="first-round-decision",
            expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce),
            expected_head_sha=HEAD_B, outcome="allow_more", additional_rounds=1, reason="One more round",
        )
        async with async_sessionmaker(writer.bind, expire_on_commit=False)() as reader:
            stale = await reader.get(GithubWorkItem, case.item.id)
            scope = await reader.get(TeamGithubScope, case.scope.id)
            await reader.commit()
            await decide(writer, case.item, case.scope, decision, actor=ACTOR)
            with pytest.raises(ValueError, match="review_round_context_changed"):
                await decide(reader, stale, scope, decision.model_copy(update={"operation_id": "second-decision"}), actor=ACTOR)
            await reader.rollback()
        await writer.refresh(case.item)
        assert case.item.review_round_state["extended_limit"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawn_only", [False, True])
@pytest.mark.parametrize("legacy_disposition", ["deferred", "superseded", "scheduler"])
async def test_standalone_and_submitted_revision_verdict_share_one_round(db, monkeypatch, tmp_path, withdrawn_only, legacy_disposition):
    from app.services.github_head_acceptance_service import record_head_review
    from tests.agent_teams.test_scope_amendments import _make_healthy_attempt, _make_submitted_attempt, record_changes

    attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
    await _make_submitted_attempt(db, attempt)
    from app.models.database import AgentTeamSlot

    attempt.scope.max_review_rounds = 1
    (await db.get(AgentTeamSlot, attempt.reviewer.team_slot_id)).role = "verifier"
    await db.commit()
    revision_review = await record_changes(db, attempt)
    if not withdrawn_only:
        await record_head_review(
            db, attempt.item, dispatch_nonce=attempt.item.dispatch_nonce, head_sha=attempt.head,
            reviewer_member_id=attempt.reviewer.id, verdict="changes_required", summary="Same reviewed head",
            evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-124",
        )
    assert attempt.item.dispatch_status == "verifying"
    if withdrawn_only:
        revision_review.status = "withdrawn"
        await db.commit()
    next_head = "a" * 40 if attempt.head != "a" * 40 else "b" * 40
    attempt.pull["head"]["sha"] = next_head
    await record_head_review(
        db, attempt.item, dispatch_nonce=attempt.item.dispatch_nonce, head_sha=next_head,
        reviewer_member_id=attempt.reviewer.id, verdict="changes_required", summary="Another distinct head",
        evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-125",
    )
    if withdrawn_only:
        assert attempt.item.dispatch_status == "verifying"
        attempt.pull["head"]["sha"] = "c" * 40
        await record_head_review(
            db, attempt.item, dispatch_nonce=attempt.item.dispatch_nonce, head_sha="c" * 40,
            reviewer_member_id=attempt.reviewer.id, verdict="changes_required", summary="Second distinct live head",
            evidence_url="https://github.com/o/approval/pull/5#pullrequestreview-126",
        )
    from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item
    from app.services.github_watcher_service import defer_milestone_exit

    with pytest.raises(ValueError, match="review_round_end_required"):
        if legacy_disposition == "scheduler":
            await defer_milestone_exit(db, attempt.scope, attempt.item, "V2")
        else:
            request = EndStoppedItemRequest(
                operation_id="legacy-end", expected_dispatch_generation=public_generation(attempt.item.id, attempt.item.dispatch_nonce),
                expected_scope_revision=attempt.item.active_scope_revision, outcome=legacy_disposition, reason="Legacy disposition",
                target_milestone="V2" if legacy_disposition == "deferred" else None,
                superseding_pr_number=6 if legacy_disposition == "superseded" else None,
            )
            await end_stopped_item(db, attempt.item, attempt.scope, request, actor=ACTOR)
    await db.refresh(attempt.item)
    await db.refresh(attempt.workspace)
    assert attempt.item.pr_number == 5 and attempt.item.dispatch_status == "escalated"
    assert attempt.item.review_round_state["stop_head"] == (HEAD_C if withdrawn_only else next_head)
    assert await db.scalar(select(FactoryAuditEvent.id).where(FactoryAuditEvent.event_kind == "stopped_work_item_ended")) is None
    assert round_evidence(attempt.item)["round_count"] == 2
    assert attempt.item.escalation_reason == REVIEW_LIMIT
    assert attempt.workspace.leased_item_id == attempt.item.id
