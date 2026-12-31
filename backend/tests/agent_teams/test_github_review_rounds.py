"""Review limits use distinct exact heads and preserve decision authority."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import time
from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import (
    GithubWorkItem,
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubHeadReview, GithubMaintenanceEvent, GithubWorkspace,
    MailMessage, MailTeamMember, TeamDirector, TeamGithubScope,
)
from app.services.agent_mail_service import agent_mail_service
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_client import GithubClientResponseError, github_client
from app.services import github_end_stopped_item_service as end_service
from app.services.github_end_stopped_item_service import EndStoppedItemRequest, end_stopped_item
from app.services.github_head_acceptance_service import gate_note, record_head_review
from app.services.github_review_round_service import REVIEW_LIMIT, ReviewRoundDecision, decide, round_evidence
from app.services.github_workspace_service import github_workspace_service
from app.services.team_directors_service import serialize_policy_write
from mcp_shim.work_remaining_protocol import public_generation
from tests.agent_teams.test_head_acceptance import HEAD_A, HEAD_B, make_case, slot_member
from tests.agent_teams.test_end_stopped_work_item import _git_base, _team_director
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
    assert evidence["rounds"][-1]["findings"][0]["security"] == "not_security"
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
    assert len(notices) == 2 and all("one round away" in notice.body_markdown for notice in notices)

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
    assert len(notices) == 2


async def stopped_team_case(db, monkeypatch, *, folder, repo_ids):
    """A review stop in a team whose members saved ``folder``, with one builder without a part in the item."""
    case = await review_case(db, monkeypatch, 1)
    await slot_member(db, case.scope, role="implementer", name="Builder")
    for index, row in enumerate([*(await db.scalars(select(AgentTeamSlot).order_by(AgentTeamSlot.id))).all(),
                                 *(await db.scalars(select(MailTeamMember).order_by(MailTeamMember.id))).all()]):
        row.repo_path, row.repo_id = folder, repo_ids[index % len(repo_ids)]
    await db.commit()
    await case.record(HEAD_A, "changes_required")
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required")
    return case


async def decide_stop(db, case, outcome):
    """Take the decision twice, as a client does when it sends it again."""
    fields = dict(operation_id=f"stop-{outcome}", expected_head_sha=HEAD_B, outcome=outcome, reason="Decided",
                  expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce))
    if outcome == "allow_more":
        request = ReviewRoundDecision(additional_rounds=1, **fields)
        first, again = [(await decide(db, case.item, case.scope, request, actor=ACTOR))["status"] for _ in range(2)]
        assert (first, again) == ("decided", "already_decided")
    else:
        request = EndStoppedItemRequest(expected_scope_revision=0, **fields)
        first, again = [(await end_stopped_item(db, case.item, case.scope, request, actor=ACTOR))["status"]
                        for _ in range(2)]
        assert (first, again) == ("ended", "already_ended")
    await db.refresh(case.item)
    assert case.item.dispatch_status == ("ready_for_review" if outcome == "allow_more" else "cancelled")


async def decision_recipients(db):
    return sorted((await db.scalars(select(MailMessage.recipient_member_id).where(
        MailMessage.payload["kind"].as_string() == "review_round_decision"))).all())


async def leader_and_owner(db, case):
    preset = await db.get(AgentTeamPreset, case.scope.preset_id)
    return sorted((await db.scalars(select(MailTeamMember.id).where(
        MailTeamMember.team_slot_id.in_([preset.leader_slot_id, case.item.owner_slot_id])))).all())


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["allow_more", "ended"])
@pytest.mark.parametrize("folder,repo_ids", [("/tmp/r", ["r"]), ("/tmp/elsewhere", ["r"]), ("/tmp/r", ["r", "s"])],
                         ids=["scope-folder", "other-folder", "two-repository-ids"])
async def test_decision_mail_goes_once_to_the_leader_and_the_owner(db, monkeypatch, folder, repo_ids, outcome):
    case = await stopped_team_case(db, monkeypatch, folder=folder, repo_ids=repo_ids)
    expected = await leader_and_owner(db, case)
    assert len(expected) == 2

    await decide_stop(db, case, outcome)

    assert await decision_recipients(db) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["allow_more", "ended"])
async def test_a_failed_decision_mail_keeps_the_decision_and_the_other_mail(db, monkeypatch, outcome):
    case = await stopped_team_case(db, monkeypatch, folder="/tmp/r", repo_ids=["r"])
    leader, owner = await leader_and_owner(db, case)
    respond = agent_mail_service._message_response

    async def failing_for_the_leader(session, message, **kwargs):
        if message.recipient_member_id == leader:  # the Mail is written already, after its own savepoint
            raise ValueError("synthetic send failure")
        return await respond(session, message, **kwargs)

    monkeypatch.setattr(agent_mail_service, "_message_response", failing_for_the_leader)

    await decide_stop(db, case, outcome)

    assert await decision_recipients(db) == [owner]


@pytest.mark.asyncio
async def test_a_mail_failure_that_loses_the_transaction_refuses_the_decision(db, monkeypatch):
    case = await stopped_team_case(db, monkeypatch, folder="/tmp/r", repo_ids=["r"])

    async def losing_the_transaction(session, request, **kwargs):
        await (await session.connection()).exec_driver_sql("ROLLBACK")  # as SQLite does on a full disk
        raise ValueError("synthetic send failure")

    monkeypatch.setattr(agent_mail_service, "_create_message_row", losing_the_transaction)

    with pytest.raises(OperationalError, match="no such savepoint"):
        await decide_stop(db, case, "allow_more")

    await db.rollback()
    await db.refresh(case.item)
    assert case.item.dispatch_status == "escalated"
    assert await db.scalar(select(GithubMaintenanceEvent)) is None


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


SECURITY = "unsafe change (security, data loss)"


async def stopped_case(db, monkeypatch, *, causes=None, first=None, worktree=None, **stop):
    """A review stop at HEAD_B. Issues 41 to 43 are open, issue 44 is closed, 45 is a pull request."""
    case = await review_case(db, monkeypatch, 1)
    case.scope.review_causes = causes
    await db.commit()

    async def get_issue(owner, repo, number, *, token=None):
        if number == 45:
            raise GithubClientResponseError("GitHub progress issue identity was invalid")
        return {"number": number, "state": "open" if number < 44 else "closed"} if number < 46 else None

    monkeypatch.setattr(github_client, "get_issue", get_issue)
    if worktree is not None:  # leased before the stop, so the stop records this lease
        db.add(GithubWorkspace(scope_id=case.scope.id, kind="worktree", path=str(worktree), lease_token="test-lease",
                               leased_item_id=case.item.id, leased_at=datetime.utcnow()))
        await db.commit()
    await case.record(HEAD_A, "changes_required", **(first or {"cause": causes[-1] if causes else "other"}))
    case.move_head(HEAD_B)
    await case.record(HEAD_B, "changes_required", evidence_url=PR_LINK + "79",
                      **(stop or {"cause": "wrong result or data"}))
    assert case.item.escalation_reason == REVIEW_LIMIT
    return case


def decision(case, outcome, head=HEAD_B, **value):
    if outcome == "accept_with_follow_up":
        value.setdefault("follow_up_issue", 41)
    elif outcome == "split":
        value.setdefault("part_issue_numbers", [43, 42])
    return ReviewRoundDecision(
        operation_id=f"decide-{outcome}", expected_head_sha=head, outcome=outcome, reason="Decided",
        expected_dispatch_generation=public_generation(case.item.id, case.item.dispatch_nonce), **value)


async def accept(db, case, **value):
    return await decide(db, case.item, case.scope, decision(case, "accept_with_follow_up", **value), actor=ACTOR)


async def roll_back(db, case):
    """Drop what a refused decision did and read the rows again."""
    await db.rollback()
    for row in (case.item, case.scope, case.verifier):
        await db.refresh(row)


async def refused(db, case):
    """The follow-up is refused for a security or unknown finding, and the stop is unchanged."""
    with pytest.raises(GithubApprovalError, match="review_round_security_finding_unresolved"):
        await accept(db, case)
    await roll_back(db, case)
    assert case.item.dispatch_status == "escalated"


async def security_acceptance(case, summary="Security checked"):
    return await case.record(HEAD_B, review_kind="security", summary=summary)


def shown_acceptances(case):
    return [(row["head_sha"], row["reviewer_member_id"]) for row in round_evidence(case.item)["security_acceptances"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("causes,finding,label", [
    (["security problem", "other"], {"cause": "security problem"}, "unknown"),
    (None, {"cause": None}, "unknown"),
    (["wrong result or data", "other"], {"cause": "wrong result or data"}, "unknown"),
    (None, {"review_kind": "security", "cause": "other"}, "security"),
    (None, {"cause": SECURITY}, "security"),
], ids=["own-cause", "no-cause", "list-without-security", "kind-security", "security-cause"])
async def test_a_security_or_unknown_finding_refuses_the_follow_up_until_a_security_acceptance(
        db, monkeypatch, causes, finding, label):
    case = await stopped_case(db, monkeypatch, causes=causes, **finding)
    assert round_evidence(case.item)["rounds"][-1]["findings"][0]["security"] == label
    await refused(db, case)
    await case.record(HEAD_B, summary="A general acceptance is not a security acceptance")
    await refused(db, case)
    assert shown_acceptances(case) == []

    acceptance = await security_acceptance(case)

    assert shown_acceptances(case) == [(HEAD_B, case.verifier.id)]
    assert (await accept(db, case))["status"] == "decided"
    assert case.item.dispatch_status == "ready_for_review"
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "review_round_decision"))
    assert (event.after_values["review_id"], event.after_values["reviewer_member_id"]) == (
        acceptance.id, case.verifier.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["changes_required", "replaced", "reviewer_lost"])
async def test_a_withdrawn_security_acceptance_does_not_allow_the_follow_up(db, monkeypatch, how):
    case = await stopped_case(db, monkeypatch, cause=SECURITY)
    acceptance = await security_acceptance(case)
    if how == "changes_required":
        await case.record(HEAD_B, "changes_required", review_kind="security", cause=SECURITY, summary="Not safe")
        assert shown_acceptances(case) == []
    elif how == "replaced":  # nothing newer is a finding: only the status of the row refuses
        acceptance.status = "superseded"
        await db.commit()
    else:
        (await db.get(AgentTeamSlot, case.verifier.team_slot_id)).enabled = False
        await db.commit()

    await refused(db, case)


@pytest.mark.asyncio
async def test_a_security_acceptance_must_be_newer_than_each_finding(db, monkeypatch):
    case = await stopped_case(db, monkeypatch, cause=SECURITY)
    await security_acceptance(case)
    _, second = await slot_member(db, case.scope, role="verifier", name="V2")
    await case.record(HEAD_B, "changes_required", member=second, evidence_url=PR_LINK + "80",
                      cause="wrong result or data")  # not a security finding: the acceptance must still be newer
    await refused(db, case)
    await security_acceptance(case)  # the same verdict again keeps its time
    await refused(db, case)

    await security_acceptance(case, summary="Security checked again")

    assert (await accept(db, case))["status"] == "decided"


async def set_clock_back(db, finding, acceptance):
    finding.created_at = acceptance.created_at - timedelta(seconds=60)
    await db.commit()


@pytest.mark.asyncio
async def test_a_head_finding_after_the_acceptance_refuses_the_follow_up_with_the_clock_set_back(db, monkeypatch):
    case = await stopped_case(db, monkeypatch, cause=SECURITY)
    acceptance = await security_acceptance(case)
    _, second = await slot_member(db, case.scope, role="verifier", name="V2")
    finding = await case.record(HEAD_B, "changes_required", member=second, evidence_url=PR_LINK + "80")
    await set_clock_back(db, finding, acceptance)
    await refused(db, case)

    again = await security_acceptance(case, summary="Security checked again")
    await set_clock_back(db, again, acceptance)  # the recorded order counts, not the time

    assert (await accept(db, case))["status"] == "decided"


@pytest.mark.asyncio
async def test_a_revision_finding_after_the_acceptance_refuses_the_follow_up_with_the_clock_set_back(
        db, monkeypatch, tmp_path):
    from app.services.github_head_acceptance_service import record_head_review
    from tests.agent_teams.test_scope_amendments import _make_healthy_attempt, _make_submitted_attempt, record_changes

    attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
    await _make_submitted_attempt(db, attempt)
    attempt.scope.max_review_rounds = 1
    (await db.get(AgentTeamSlot, attempt.reviewer.team_slot_id)).role = "verifier"
    await db.commit()
    monkeypatch.setattr(github_client, "get_issue", AsyncMock(return_value={"number": 41, "state": "open"}))

    async def record(head, verdict, number, **value):
        attempt.pull["head"]["sha"] = head
        return await record_head_review(
            db, attempt.item, dispatch_nonce=attempt.item.dispatch_nonce, head_sha=head,
            reviewer_member_id=attempt.reviewer.id, verdict=verdict, summary=f"Review {number}",
            evidence_url=f"https://github.com/o/approval/pull/5#pullrequestreview-{number}", **value)

    async def follow_up(operation):
        return await decide(db, attempt.item, attempt.scope, ReviewRoundDecision(
            operation_id=operation, expected_head_sha=attempt.head, outcome="accept_with_follow_up",
            follow_up_issue=41, reason="Decided",
            expected_dispatch_generation=public_generation(attempt.item.id, attempt.item.dispatch_nonce),
        ), actor=ACTOR)

    await record("a" * 40 if attempt.head != "a" * 40 else "b" * 40, "changes_required", 124)
    acceptance = await record(attempt.head, "accepted", 126, review_kind="security")
    # The revision finding is recorded after the acceptance and makes the stop. A stopped item takes no revision review.
    finding = await record_changes(db, attempt)
    assert attempt.item.escalation_reason == REVIEW_LIMIT
    await set_clock_back(db, finding, acceptance)

    with pytest.raises(GithubApprovalError, match="review_round_security_finding_unresolved"):
        await follow_up("before")
    await db.rollback()
    for row in (attempt.item, attempt.scope, attempt.reviewer):
        await db.refresh(row)
    await record(attempt.head, "accepted", 127, review_kind="security")

    assert (await follow_up("after"))["status"] == "decided"


@pytest.mark.asyncio
async def test_follow_up_lifts_the_stop_once_and_replaces_no_review(db, monkeypatch):
    case = await stopped_case(db, monkeypatch)
    expected = await leader_and_owner(db, case)

    assert (await accept(db, case))["status"] == "decided"
    assert (await accept(db, case))["status"] == "already_decided"

    assert case.item.dispatch_status == "ready_for_review" and case.item.escalation_reason is None
    assert await gate_note(db, case.scope, case.item, HEAD_B) == f"Reviewer requires changes at head {HEAD_B[:7]}."
    assert await decision_recipients(db) == expected
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == "review_round_decision"))).all()
    assert [(event.after_values["outcome"], event.after_values["follow_up_issue"]) for event in events] == [
        ("accept_with_follow_up", 41)]
    case.move_head(HEAD_C)
    await case.record(HEAD_C, "changes_required")
    assert case.item.escalation_reason == REVIEW_LIMIT


@pytest.mark.asyncio
async def test_follow_up_needs_the_reviewed_current_head(db, monkeypatch):
    case = await stopped_case(db, monkeypatch)
    case.move_head(HEAD_C)
    for head, code in ((HEAD_B, "review_round_context_changed"), (HEAD_C, "review_round_head_not_reviewed")):
        with pytest.raises(ValueError, match=code):
            await accept(db, case, head=head)
        await roll_back(db, case)
    assert case.item.dispatch_status == "escalated"


@pytest.mark.asyncio
@pytest.mark.parametrize("number,code", [(1, "differ"), (44, "not_open"), (45, "not_open"), (46, "not_open")])
async def test_follow_up_and_parts_must_be_other_open_issues(db, monkeypatch, number, code):
    case = await stopped_case(db, monkeypatch)
    for request in (decision(case, "accept_with_follow_up", follow_up_issue=number),
                    decision(case, "split", part_issue_numbers=[42, number])):
        with pytest.raises(ValueError, match=f"review_round_issue_(must_)?{code}"):
            await decide(db, case.item, case.scope, request, actor=ACTOR)
        await roll_back(db, case)
    assert case.item.dispatch_status == "escalated" and case.item.attention_disposition is None


@pytest.mark.parametrize("outcome,value", [
    ("allow_more", {}), ("split", {"part_issue_numbers": [42]}), ("split", {"part_issue_numbers": [42, 42]}),
    ("accept_with_follow_up", {"follow_up_issue": 0}), ("split", {"part_issue_numbers": [42, 43], "additional_rounds": 1}),
])
def test_each_outcome_takes_only_its_own_value(outcome, value):
    with pytest.raises(ValidationError):
        ReviewRoundDecision(operation_id="x", expected_dispatch_generation="0" * 64, expected_head_sha=HEAD_A,
                            reason="r", outcome=outcome, **value)


async def leased_split_case(db, monkeypatch, tmp_path):
    case = await stopped_case(db, monkeypatch, cause=SECURITY)
    _git_base(tmp_path)
    case.scope.base_ref = "origin/release/test"  # a primary checkout is released only without commits of its own
    workspace = GithubWorkspace(scope_id=case.scope.id, kind="primary", path=str(tmp_path), lease_token="test-lease",
                                leased_item_id=case.item.id, leased_at=datetime.utcnow())
    db.add(workspace)
    await db.commit()
    return case, workspace


@pytest.mark.asyncio
async def test_split_records_the_parts_and_ends_the_item_with_its_open_pull_request(db, monkeypatch, tmp_path):
    case, workspace = await leased_split_case(db, monkeypatch, tmp_path)
    expected = await leader_and_owner(db, case)
    async with _team_director(db, case.scope.preset_id) as director:
        url = (f"/api/v1/agent-teams/presets/{case.scope.preset_id}/work-items/{case.item.id}"
               "/review-round-decision")
        body = decision(case, "split").model_dump(mode="json", exclude_none=True)
        first, again = await director.post(url, json=body), await director.post(url, json=body)

    assert (first.json(), again.json()) == (
        {"status": "decided", "outcome": "split"}, {"status": "already_decided", "outcome": "split"})
    await db.refresh(case.item)
    await db.refresh(workspace)
    assert case.item.dispatch_status == "cancelled" and workspace.leased_item_id is None
    assert case.item.status_note.startswith("Split into #42, #43.")
    assert case.item.attention_disposition["part_issue_numbers"] == [42, 43]
    assert case.client.pull["state"] == "open"
    assert await decision_recipients(db) == expected
    for kind in ("review_round_decision", "stopped_work_item_ended"):
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == kind))
        assert event.after_values["outcome"] == ("split" if kind == "review_round_decision" else "ended")


@pytest.mark.asyncio
async def test_split_without_authority_at_settlement_changes_nothing(db, monkeypatch, tmp_path):
    case, workspace = await leased_split_case(db, monkeypatch, tmp_path)

    async def refused():
        raise HTTPException(403, detail="not_team_director")

    with pytest.raises(HTTPException):
        await decide(db, case.item, case.scope, decision(case, "split"), actor=ACTOR, before_commit=refused)
    await db.rollback()
    await db.refresh(case.item)
    await db.refresh(workspace)
    assert case.item.dispatch_status == "escalated" and workspace.leased_item_id == case.item.id
    assert case.item.attention_disposition is None
    assert await db.scalar(select(GithubMaintenanceEvent)) is None and await decision_recipients(db) == []


@asynccontextmanager
async def file_database(path):
    """A SQLite file in WAL mode, as a controller has it. It has one writer lock for all sessions."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    @event.listens_for(engine.sync_engine, "connect")
    def wal(connection, _record):
        connection.cursor().execute("PRAGMA journal_mode=WAL")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_splits_at_once_end_the_item_one_time_and_block_no_other_writer(monkeypatch, tmp_path):
    async with file_database(tmp_path / "factory.db") as db:
        case = await stopped_case(db, monkeypatch)
        workspace = GithubWorkspace(scope_id=case.scope.id, kind="worktree", path=str(tmp_path / "tree"),
                                    lease_token="test-lease", leased_item_id=case.item.id, leased_at=datetime.utcnow())
        db.add(workspace)
        await db.commit()
        holds_workspace_lock, done = asyncio.Event(), asyncio.Event()

        async def snapshot(_workspace):
            holds_workspace_lock.set()
            await asyncio.sleep(0.5)  # the second request arrives now and reaches the same lock
            return {}

        # The second request waits on the workspace lock, which binds it to this test's loop: use a fresh table.
        monkeypatch.setattr(github_workspace_service, "_config_locks", {})
        monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", snapshot)
        for name in ("delegated_release_blocker", "revoke_push_token", "remove_managed_worktree_config"):
            monkeypatch.setattr(github_workspace_service, name, AsyncMock(return_value=None))

        async def other_writer():
            longest = 0.0
            async with async_sessionmaker(db.bind)() as other:
                while not done.is_set():
                    start = time.monotonic()
                    await other.execute(update(AgentTeamPreset).values(name=AgentTeamPreset.name))
                    await other.commit()
                    longest = max(longest, time.monotonic() - start)
                    await asyncio.sleep(0.05)
            return longest

        async with _team_director(db, case.scope.preset_id) as director:
            url = (f"/api/v1/agent-teams/presets/{case.scope.preset_id}/work-items/{case.item.id}"
                   "/review-round-decision")
            body = decision(case, "split").model_dump(mode="json", exclude_none=True)
            writer = asyncio.create_task(other_writer())
            first = asyncio.create_task(director.post(url, json=body))
            await asyncio.wait_for(holds_workspace_lock.wait(), 10)
            second = await director.post(url, json=body)
            first = await first
            done.set()

        assert await writer < 3
        assert [(r.status_code, r.json().get("status")) for r in (first, second)] == [
            (200, "decided"), (200, "already_decided")]
        await db.refresh(case.item)
        await db.refresh(workspace)
        assert case.item.dispatch_status == "cancelled" and workspace.leased_item_id is None
        events = (await db.scalars(select(FactoryAuditEvent.id).where(
            FactoryAuditEvent.event_kind == "stopped_work_item_ended"))).all()
        assert len(events) == 1


async def stopped_route_case(db, monkeypatch, tmp_path):
    """A stopped item with a leased worktree, and a second reviewer for a verdict that arrives later."""
    case = await stopped_case(db, monkeypatch, worktree=tmp_path / "tree")
    _, second = await slot_member(db, case.scope, role="verifier", name="V2")
    monkeypatch.setattr(github_workspace_service, "snapshot_worktree_config", AsyncMock(return_value={}))
    for name in ("delegated_release_blocker", "revoke_push_token", "remove_managed_worktree_config"):
        monkeypatch.setattr(github_workspace_service, name, AsyncMock(return_value=None))
    return case, second


def while_github_answers(monkeypatch, case, happens):
    """Run ``happens(read)`` inside each GitHub read of the request. Reads made by ``happens`` do not run it."""
    busy, reads = [False], []
    get_issue = github_client.get_issue

    def hook(name, answer):
        async def read(*args, **kwargs):
            value = await answer(*args, **kwargs)
            if not busy[0]:
                busy[0] = True
                reads.append(name)
                await happens(name)
                busy[0] = False
            return value
        return read

    async def token(_scope):
        return None

    async def pull(*args, **kwargs):
        return {**case.client.pull, "head": dict(case.client.pull["head"])}

    monkeypatch.setattr(github_approval_service, "github_read_token", hook("token", token))
    monkeypatch.setattr(github_client, "get_pull", hook("pull", pull))
    monkeypatch.setattr(github_client, "get_issue", hook("issue", get_issue))
    return reads


async def send(db, case, outcome):
    """One decision through its route. "end_stopped" is the plain end action."""
    url = f"/api/v1/agent-teams/presets/{case.scope.preset_id}/work-items/{case.item.id}"
    if outcome == "end_stopped":
        url += "/end-stopped"
        body = {"operation_id": "plain-end", "outcome": "ended", "expected_head_sha": HEAD_B, "reason": "Ended",
                "expected_dispatch_generation": public_generation(case.item.id, case.item.dispatch_nonce),
                "expected_scope_revision": case.item.active_scope_revision}
    else:
        url += "/review-round-decision"
        value = {"additional_rounds": 1} if outcome == "allow_more" else {}
        body = decision(case, outcome, **value).model_dump(mode="json", exclude_none=True)
    async with _team_director(db, case.scope.preset_id) as director:
        return await director.post(url, json=body)


OUTCOMES = ["allow_more", "accept_with_follow_up", "split", "end_stopped"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_a_slow_github_read_blocks_no_other_writer(monkeypatch, tmp_path, outcome):
    async with file_database(tmp_path / "factory.db") as db:
        case, _ = await stopped_route_case(db, monkeypatch, tmp_path)
        other = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'factory.db'}", connect_args={"timeout": 0.2})

        async def write(_read):  # fails with "database is locked" while the request holds the writer lock
            async with async_sessionmaker(other)() as session:
                await serialize_policy_write(session)
                await session.commit()

        reads = while_github_answers(monkeypatch, case, write)
        response = await send(db, case, outcome)
        await other.dispose()

        assert response.status_code == 200, response.text
        assert reads.count("pull") == (2 if outcome == "split" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("change", ["role", "finding", "lease", "pause"])
async def test_a_change_during_the_github_reads_refuses_the_decision(monkeypatch, tmp_path, outcome, change):
    async with file_database(tmp_path / "factory.db") as db:
        case, second = await stopped_route_case(db, monkeypatch, tmp_path)
        item_id, done = case.item.id, []

        async def happen(read):
            if done or read != "pull":
                return
            done.append(read)
            if change == "pause":
                monkeypatch.setattr(end_service, "hold_code", lambda: "operator_hold")
                return
            async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
                if change == "role":
                    await other.execute(delete(TeamDirector))
                elif change == "lease":
                    await other.execute(update(GithubWorkspace).values(leased_at=datetime.utcnow()))
                else:
                    await record_head_review(
                        other, await other.get(GithubWorkItem, item_id), dispatch_nonce=case.item.dispatch_nonce,
                        head_sha=HEAD_B, reviewer_member_id=second.id, verdict="changes_required", cause=SECURITY,
                        summary="Found during the reads", evidence_url=PR_LINK + "90")
                await other.commit()

        while_github_answers(monkeypatch, case, happen)
        response = await send(db, case, outcome)

        assert done and response.status_code == (403 if change == "role" else 409), response.text
        async with async_sessionmaker(db.bind)() as other:
            assert (await other.get(GithubWorkItem, item_id)).dispatch_status == "escalated"
            assert await other.scalar(select(GithubMaintenanceEvent)) is None
            assert await other.scalar(select(GithubWorkspace.leased_item_id)) == item_id


@pytest.mark.asyncio
async def test_a_head_that_moves_after_the_read_does_not_stop_the_plain_end(monkeypatch, tmp_path):
    async with file_database(tmp_path / "factory.db") as db:
        case, _ = await stopped_route_case(db, monkeypatch, tmp_path)

        async def move(read):
            if read == "pull":
                case.client.pull["head"] = dict(case.client.pull["head"], sha=HEAD_C)

        while_github_answers(monkeypatch, case, move)
        response = await send(db, case, "end_stopped")

        assert response.status_code == 200, response.text
        ended = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "stopped_work_item_ended"))
        assert ended.after_values["head_sha"] == HEAD_B  # the head that was read
        await case.tick()
        assert case.item.dispatch_status == "cancelled" and case.client.merge_calls == 0
        assert await gate_note(db, case.scope, case.item, HEAD_C) is not None  # no acceptance of the new head



@pytest.mark.asyncio
async def test_the_same_decision_sent_again_during_the_reads_is_one_decision(monkeypatch, tmp_path):
    async with file_database(tmp_path / "factory.db") as db:
        case, _ = await stopped_route_case(db, monkeypatch, tmp_path)
        item_id, scope_id, again = case.item.id, case.scope.id, []

        async def send_again(read):
            if read == "pull":
                async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
                    again.append(await decide(
                        other, await other.get(GithubWorkItem, item_id), await other.get(TeamGithubScope, scope_id),
                        decision(case, "allow_more", additional_rounds=1), actor=ACTOR))

        while_github_answers(monkeypatch, case, send_again)
        response = await send(db, case, "allow_more")

        assert [row["status"] for row in again] == ["decided"]
        assert response.json()["status"] == "already_decided", response.text
        assert len((await db.scalars(select(GithubMaintenanceEvent))).all()) == 1


AGAIN = [("split", True, 1), ("split", True, 2), ("split", False, 1), ("split", False, 2),
         ("end_stopped", True, 1), ("end_stopped", False, 1)]


async def sent_again_during_a_read(db, monkeypatch, tmp_path, outcome, leased, at, *, change=None, after=None):
    """The request, and the same request that finishes during its ``at``-th read of the pull request."""
    if leased:
        case, _ = await stopped_route_case(db, monkeypatch, tmp_path)
    else:
        case = await stopped_case(db, monkeypatch)
    item_id, scope_id, first, pulls = case.item.id, case.scope.id, [], []

    async def send_again(read):
        if read != "pull":
            return
        pulls.append(read)
        if len(pulls) != at:
            return
        async with async_sessionmaker(db.bind, expire_on_commit=False)() as other:
            item, scope = await other.get(GithubWorkItem, item_id), await other.get(TeamGithubScope, scope_id)
            if outcome == "split":
                request = decision(case, outcome).model_copy(update=change or {})
                first.append(await decide(other, item, scope, request, actor=ACTOR))
            else:
                request = EndStoppedItemRequest(
                    operation_id="plain-end", outcome="ended", expected_head_sha=HEAD_B, reason="Ended",
                    expected_dispatch_generation=public_generation(item.id, item.dispatch_nonce),
                    expected_scope_revision=item.active_scope_revision).model_copy(update=change or {})
                first.append(await end_stopped_item(other, item, scope, request, actor=ACTOR))
        if after is not None:
            await after()

    while_github_answers(monkeypatch, case, send_again)
    return await send(db, case, outcome), first


async def recorded_once(db, outcome):
    """One ended item: one record per operation and one audit record of each kind."""
    split = outcome == "split"
    assert len((await db.scalars(select(GithubMaintenanceEvent))).all()) == (2 if split else 1)
    kinds = (await db.scalars(select(FactoryAuditEvent.event_kind))).all()
    assert kinds.count("stopped_work_item_ended") == 1 and kinds.count("review_round_decision") == int(split)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, leased, at", AGAIN)
async def test_a_repeat_during_the_reads_gets_the_already_answer(monkeypatch, tmp_path, outcome, leased, at):
    async with file_database(tmp_path / "factory.db") as db:
        response, first = await sent_again_during_a_read(db, monkeypatch, tmp_path, outcome, leased, at)

        assert [row["status"] for row in first] == ["decided" if outcome == "split" else "ended"]
        assert response.status_code == 200, response.text
        assert response.json()["status"] == ("already_decided" if outcome == "split" else "already_ended")
        await recorded_once(db, outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, leased, at", AGAIN)
@pytest.mark.parametrize("change", [{"operation_id": "another"}, {"reason": "Other words"}])
async def test_another_request_during_the_reads_is_still_refused(monkeypatch, tmp_path, outcome, leased, at, change):
    async with file_database(tmp_path / "factory.db") as db:
        response, first = await sent_again_during_a_read(
            db, monkeypatch, tmp_path, outcome, leased, at, change=change)

        assert first and response.status_code == 409, response.text
        assert ("operation_conflict" in response.text) == ("reason" in change)  # other content, the same id
        await recorded_once(db, outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, leased, at", AGAIN)
@pytest.mark.parametrize("lost", ["role", "pause"])
async def test_a_repeat_gets_no_answer_without_authority(monkeypatch, tmp_path, outcome, leased, at, lost):
    async with file_database(tmp_path / "factory.db") as db:

        async def lose():
            if lost == "pause":
                monkeypatch.setattr(end_service, "hold_code", lambda: "operator_hold")
                return
            async with async_sessionmaker(db.bind)() as other:
                await other.execute(delete(TeamDirector))
                await other.commit()

        response, first = await sent_again_during_a_read(
            db, monkeypatch, tmp_path, outcome, leased, at, after=lose)

        assert first and response.status_code == (403 if lost == "role" else 409), response.text
        await recorded_once(db, outcome)
