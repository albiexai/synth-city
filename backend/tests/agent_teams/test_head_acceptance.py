"""#904: auto-merge only a head that the team's reviewer accepted (explicit, authenticated, exact-head facts)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from app.database import Base
from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    GithubHeadReview,
    GithubWorkItem,
    GithubRequiredCheckWatch,
    MailTeamMember,
)
from app.models.schemas import DEFAULT_REVIEW_CAUSES
from app.services import github_head_acceptance_service as acceptance
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_client import github_client
from app.services.github_verification_service import github_verification_service
from tests.agent_teams.test_github_verification_service import _HoldClient, _item, _scope, db  # noqa: F401
from tests.agent_teams.test_github_verification_service import _database
from tests.agent_teams.test_scope_amendments import _amendment_database
from tests.agent_teams.test_scope_amendments import _make_healthy_attempt
from tests.agent_teams.test_scope_amendments import _make_submitted_attempt

HEAD_A = "a" * 40
HEAD_B = "b" * 40
CI = [{"name": "ci", "status": "completed", "conclusion": "success"}]
EVIDENCE = "https://github.com/o/r/pull/5#pullrequestreview-77"


@pytest.fixture(autouse=True)
def enforcement(monkeypatch):
    monkeypatch.setattr(github_approval_service, "github_read_token", AsyncMock(return_value=None))


class Case:
    """An auto-merge item whose PR head can move, with a recorded verifier slot."""

    def __init__(self, db, scope, item, client, verifier, monkeypatch):
        self.db, self.scope, self.item, self.client, self.verifier = db, scope, item, client, verifier
        monkeypatch.setattr(github_client, "get_pull", AsyncMock(side_effect=lambda *a, **k: self.client.pull))

    async def tick(self):
        await github_verification_service.process_scope(self.db, self.scope, client=self.client)
        await self.db.refresh(self.item)

    def move_head(self, head):
        self.client.pull["head"] = dict(self.client.pull["head"], sha=head)
        self.item.last_verified_sha = head

    async def record(self, head, verdict="accepted", member=None, **overrides):
        values = dict(dispatch_nonce=self.item.dispatch_nonce, head_sha=head,
                      reviewer_member_id=(member or self.verifier).id, verdict=verdict,
                      summary="Reviewed the exact head", evidence_url=EVIDENCE)
        values.update(overrides)
        return await acceptance.record_head_review(self.db, self.item, **values)


async def slot_member(db, scope, *, role, name, enabled=True):
    count = len((await db.execute(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == scope.preset_id))).scalars().all())
    slot = AgentTeamSlot(preset_id=scope.preset_id, position=count, display_name=name, role=role, provider="codex-cli",
                         repo_id="r", repo_path="/tmp/r", repo_name="r", enabled=enabled)
    db.add(slot)
    await db.flush()
    member = MailTeamMember(identity_key=f"slot:{slot.id}:{name}", repo_id="r", repo_path="/tmp/r", repo_name="r",
                            display_name=name, participant_kind="team_slot", team_preset_id=scope.preset_id,
                            team_slot_id=slot.id)
    db.add(member)
    await db.commit()
    return slot, member


async def make_case(db, monkeypatch, *, labels=None, **item_values):
    scope = await _scope(db, merge_policy="auto", review_hold_label="review-hold" if labels else None)
    item = await _item(db, scope, dispatch_status="ready_for_review", pr_number=5, last_verified_sha=HEAD_A,
                       dispatch_nonce="nonce-1", **item_values)
    client = _HoldClient(check_runs=CI)
    client.pull["head"] = dict(client.pull["head"], sha=HEAD_A)
    if labels:
        client.pull["labels"] = labels
    _, verifier = await slot_member(db, scope, role="verifier", name="V1")
    return Case(db, scope, item, client, verifier, monkeypatch)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_scope_verifier_roles_change_head_eligibility_without_allowing_the_owner(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    case.scope.verifier_roles = ["reviewer"]
    _, reviewer = await slot_member(db, case.scope, role="Reviewer", name="R1")
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await case.record(HEAD_A)
    assert (await case.record(HEAD_A, member=reviewer)).reviewer_member_id == reviewer.id
    case.item.owner_slot_id = reviewer.team_slot_id
    await db.commit()
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await case.record(HEAD_A, member=reviewer)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_exact_head_reviews_coexist_and_replay_within_their_kind(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    general = await case.record(HEAD_A)
    security = await case.record(HEAD_A, review_kind="security")

    assert general.review_kind == "general" and security.review_kind == "security"
    assert security.id != general.id
    assert (await case.record(HEAD_A)).id == general.id
    assert (await case.record(HEAD_A, review_kind="security")).id == security.id

    replacement = await case.record(HEAD_A, review_kind="security", summary="Second security review")
    await db.refresh(security)
    await db.refresh(general)
    assert security.status == "superseded" and security.ended_at is not None
    assert general.status == "active" and general.ended_at is None
    assert replacement.status == "active" and replacement.review_kind == "security"

    new_general = await case.record(HEAD_A, summary="Second general review")
    await db.refresh(general)
    await db.refresh(replacement)
    assert general.status == "superseded"
    assert new_general.status == replacement.status == "active"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("security_last", [True, False], ids=["security-last", "general-last"])
async def test_latest_head_verdict_governs_auto_merge_across_review_kinds(db, monkeypatch, security_last):
    case = await make_case(db, monkeypatch)
    general = ("general", "accepted")
    security = ("security", "changes_required")
    for kind, verdict in ((general, security) if security_last else (security, general)):
        await case.record(HEAD_A, verdict=verdict, review_kind=kind)

    active_kinds = await db.scalars(select(GithubHeadReview.review_kind).where(
        GithubHeadReview.work_item_id == case.item.id, GithubHeadReview.head_sha == HEAD_A,
        GithubHeadReview.status == "active",
    ))
    assert set(active_kinds) == {"general", "security"}
    expected_note = f"Reviewer requires changes at head {HEAD_A[:7]}." if security_last else None
    assert await acceptance.gate_note(db, case.scope, case.item, HEAD_A) == expected_note
    await case.tick()
    assert case.client.merge_calls == (0 if security_last else 1)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_blocking_head_review_keeps_its_causes_and_links_the_confirmed_correction(db, monkeypatch):
    from app.models.schemas import GithubHeadReviewResponse, GithubReviewCorrection
    from app.services.github_review_causes import blocking_reviews

    case = await make_case(db, monkeypatch)
    legacy = GithubHeadReview(
        work_item_id=case.item.id, dispatch_nonce=case.item.dispatch_nonce, pr_number=case.item.pr_number,
        head_sha="d" * 40, reviewer_member_id=case.verifier.id, verdict="changes_required",
        summary="Earlier finding", evidence_url=EVIDENCE,
    )
    db.add(legacy)
    case.scope.review_causes = ["Missing boundary case", "Incorrect data"]
    await db.commit()
    assert GithubHeadReviewResponse.model_validate(legacy, from_attributes=True).cause_label == "cause not recorded"
    finding = await case.record(HEAD_A, verdict="changes_required", cause="Missing boundary case")
    finding_id = finding.id
    assert finding.cause == "Missing boundary case"
    assert finding.cause_options == ["Missing boundary case", "Incorrect data"]

    case.scope.review_causes = ["Updated cause"]
    await db.commit()
    replay = await case.record(HEAD_A, verdict="changes_required", cause="Missing boundary case")
    assert replay.id == finding_id and replay.cause_options == ["Missing boundary case", "Incorrect data"]
    with pytest.raises(GithubApprovalError, match="review_cause_not_in_scope"):
        await case.record(HEAD_A, verdict="changes_required", cause="other")
    for row in (case.scope, case.item, case.verifier, finding, legacy):
        await db.refresh(row)
    assert finding.status == "active"
    waiting = {row.review_id: row for row in await blocking_reviews(db, case.item)}
    assert waiting[legacy.id].cause_label == "cause not recorded"
    assert waiting[finding_id].cause_options == ["Missing boundary case", "Incorrect data"]

    case.move_head(HEAD_B)
    correction = GithubReviewCorrection(review_kind="head", review_id=finding_id)
    unrelated = GithubReviewCorrection(review_kind="head", review_id=999999)
    with pytest.raises(GithubApprovalError, match="review_correction_not_in_attempt"):
        await case.record(HEAD_B, corrections=[correction, unrelated])
    for row in (case.scope, case.item, case.verifier, finding, legacy):
        await db.refresh(row)
    assert finding.corrected_head_sha is None
    accepted = await case.record(HEAD_B, corrections=[correction])
    assert finding.corrected_head_sha == HEAD_B and finding.regression_test is None
    correction = correction.model_copy(update={"regression_test": "tests/test_data.py::test_boundary"})
    replay = await case.record(HEAD_B, corrections=[correction])
    assert replay.id == accepted.id and finding.regression_test == "tests/test_data.py::test_boundary"
    assert finding.cause == "Missing boundary case" and finding.cause_options == ["Missing boundary case", "Incorrect data"]
    assert finding_id not in {row.review_id for row in await blocking_reviews(db, case.item)}
    assert legacy.corrected_head_sha is None

    case.move_head("c" * 40)
    with pytest.raises(GithubApprovalError, match="review_correction_conflict"):
        await case.record("c" * 40, corrections=[correction])
    await db.refresh(finding)
    assert finding.corrected_head_sha == HEAD_B and finding.regression_test == "tests/test_data.py::test_boundary"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_head_review_rechecks_role_after_taking_the_write_lock(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    db.add(GithubRequiredCheckWatch(work_item_id=case.item.id, dispatch_nonce=case.item.dispatch_nonce,
        scope_revision=0, pr_number=5, head_sha=HEAD_A, owner_slot_id=case.item.owner_slot_id,
        policy_digest="d", reviewer_member_id=case.verifier.id, checks=[],
        observed_at=case.item.created_at, changed_at=case.item.created_at))
    await db.commit()

    execute = db.execute
    slot_id = case.verifier.team_slot_id

    async def execute_with_role_change(statement, *args, **kwargs):
        if isinstance(statement, Update) and statement.table.name == GithubHeadReview.__tablename__:
            await execute(update(AgentTeamSlot).where(AgentTeamSlot.id == slot_id)
                .values(role="implementer").execution_options(synchronize_session=False))
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", execute_with_role_change)
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await case.record(HEAD_A)
    assert await db.scalar(select(GithubHeadReview.id)) is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_green_checks_without_an_acceptance_do_not_auto_merge(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    await case.tick()
    assert case.client.merge_calls == 0 and case.item.dispatch_status != "merged"
    assert "Waiting for reviewer acceptance at aaaaaaa" in case.item.status_note


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_acceptance_at_the_current_head_lets_the_configured_merge_proceed(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    fact = await case.record(HEAD_A)
    assert fact.verdict == "accepted" and fact.status == "active" and fact.pr_number == 5
    assert "accepted head aaaaaaa" in case.item.status_note.lower()
    await case.tick()
    assert case.item.dispatch_status == "merged" and case.client.merge_head_shas == [HEAD_A]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_push_after_acceptance_waits_for_a_new_acceptance_at_the_new_head(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    case.move_head(HEAD_B)
    await case.tick()
    assert case.client.merge_calls == 0
    assert "Head changed since acceptance (accepted at aaaaaaa, head is bbbbbbb)" in case.item.status_note
    await case.record(HEAD_B)
    await case.tick()
    assert case.item.dispatch_status == "merged" and case.client.merge_head_shas == [HEAD_B]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_gate_does_not_depend_on_a_required_check_watch(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    await case.tick()
    assert case.client.merge_calls == 0  # no watch exists and the merge still waits
    db.add(GithubRequiredCheckWatch(work_item_id=case.item.id, dispatch_nonce="nonce-1", scope_revision=0, pr_number=5,
        head_sha=HEAD_A, owner_slot_id=case.item.owner_slot_id, policy_digest="d", reviewer_member_id=case.verifier.id,
        checks=[], observed_at=case.item.created_at, changed_at=case.item.created_at))
    await db.commit()
    await case.tick()
    assert case.client.merge_calls == 0  # a watch with a reviewer is not an acceptance
    await case.record(HEAD_A)
    await db.execute(GithubRequiredCheckWatch.__table__.delete())  # a cleared watch changes nothing
    await db.commit()
    await case.tick()
    assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('owner',), id="owner"),
    pytest.param(('leader', 'implementer'), id="wrong_role"),
    pytest.param(('disabled_verifier', 'other_team', 'unknown'), id="disabled_or_unbound"),
])
async def test_only_a_current_enabled_verifier_who_is_not_the_owner_may_record(cases):
    for who in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_only_a_current_enabled_verifier_who_is_not_the_owner_may_record(db, monkeypatch, who)


async def _check_only_a_current_enabled_verifier_who_is_not_the_owner_may_record(db, monkeypatch, who):
    case = await make_case(db, monkeypatch)
    preset = await db.get(AgentTeamPreset, case.scope.preset_id)
    if who in {"owner", "leader"}:
        # Give the slot the verifier role so that only the owner and Leader exclusion can refuse it.
        slot_id = case.item.owner_slot_id if who == "owner" else preset.leader_slot_id
        (await db.get(AgentTeamSlot, slot_id)).role = "verifier"
        await db.commit()
        member = (await db.execute(select(MailTeamMember).where(MailTeamMember.team_slot_id == slot_id))).scalars().first()
    elif who == "implementer":
        _, member = await slot_member(db, case.scope, role="implementer", name="B9")
    elif who == "disabled_verifier":
        _, member = await slot_member(db, case.scope, role="verifier", name="V9", enabled=False)
    elif who == "other_team":
        other = await _scope(db, merge_policy="auto", repo_name="other")
        _, member = await slot_member(db, other, role="verifier", name="V8")
    else:
        class Ghost:
            id = 999999
        member = Ghost()
    with pytest.raises(GithubApprovalError, match="current_independent_reviewer_required"):
        await case.record(HEAD_A, member=member)
    await case.tick()
    assert case.client.merge_calls == 0
    assert (await db.execute(select(GithubHeadReview))).scalars().all() == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_acceptance_stops_counting_when_the_reviewer_is_rebound_or_loses_the_role():
    cases = ('role', 'disabled', 'replaced_member')
    for change in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                case = await make_case(db, monkeypatch)
                await case.record(HEAD_A)
                slot = await db.get(AgentTeamSlot, case.verifier.team_slot_id)
                if change == "role":
                    slot.role = "implementer"
                elif change == "disabled":
                    slot.enabled = False
                else:
                    db.add(MailTeamMember(identity_key="slot:new", repo_id="r", repo_path="/tmp/r", repo_name="r", display_name="V2",
                        participant_kind="team_slot", team_preset_id=case.scope.preset_id, team_slot_id=slot.id))
                await db.commit()
                await case.tick()
                assert case.client.merge_calls == 0 and "no longer" in case.item.status_note.lower()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_later_negative_review_supersedes_an_acceptance(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    first = await case.record(HEAD_A)
    second = await case.record(HEAD_A, verdict="changes_required")
    await db.refresh(first)
    assert first.status == "superseded" and second.status == "active"
    await case.tick()
    assert case.client.merge_calls == 0 and "requires changes" in case.item.status_note.lower()
    third = await case.record(HEAD_A)
    await db.refresh(second)
    assert second.status == "superseded" and third.status == "active"
    await case.tick()
    assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_verdict_is_explicit_and_never_inferred():
    cases = ('', 'ACCEPTED', None)
    for verdict in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                case = await make_case(db, monkeypatch)
                with pytest.raises(GithubApprovalError, match="structured_review_required"):
                    await case.record(HEAD_A, verdict=verdict, summary="Accepted, looks good")
                with pytest.raises(GithubApprovalError, match="structured_review_required"):
                    await case.record(HEAD_A, summary="   ")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_replay_is_idempotent_and_leaves_one_active_fact(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    first = await case.record(HEAD_A)
    again = await case.record(HEAD_A)
    assert again.id == first.id
    rows = (await db.execute(select(GithubHeadReview).where(GithubHeadReview.status == "active"))).scalars().all()
    assert [row.id for row in rows] == [first.id]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_refused_review_link_tells_only_the_eligible_reviewer_the_accepted_form(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    refused = "https://github.com/o/r/pull/5#issuecomment-4242"
    with pytest.raises(GithubApprovalError) as error:
        await case.record(HEAD_A, evidence_url=refused)
    assert error.value.status_code == 400
    assert error.value.detail["code"] == "revision_review_evidence_invalid"
    assert "https://github.com/o/r/pull/5#pullrequestreview-<id>" in error.value.detail["message"]
    assert "4242" not in str(error.value.detail)

    _, builder = await slot_member(db, case.scope, role="builder", name="B9")
    await db.commit()
    with pytest.raises(GithubApprovalError) as error:
        await case.record(HEAD_A, evidence_url=refused, member=builder)
    assert error.value.detail == "revision_review_evidence_invalid"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('nonce',), id="changed_attempt"),
    pytest.param(('stale_head', 'malformed_head'), id="head"),
    pytest.param(('other_pr_evidence', 'not_a_review_link'), id="evidence"),
    pytest.param(('no_pr',), id="unbound_pull"),
])
async def test_the_fact_is_bound_to_this_nonce_pr_and_exact_current_head(cases):
    for bad in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                case = await make_case(db, monkeypatch)
                overrides = {"nonce": {"dispatch_nonce": "old-nonce"}, "stale_head": {"head_sha": HEAD_B},
                             "malformed_head": {"head_sha": "abc"},
                             "other_pr_evidence": {"evidence_url": "https://github.com/o/r/pull/6#pullrequestreview-1"},
                             "not_a_review_link": {"evidence_url": "https://github.com/o/r/pull/5"}, "no_pr": {}}[bad]
                if bad == "no_pr":
                    case.item.pr_number = None
                    await db.commit()
                head = overrides.pop("head_sha", HEAD_A)
                with pytest.raises(GithubApprovalError):
                    await case.record(head, **overrides)
                assert (await db.execute(select(GithubHeadReview))).scalars().all() == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_scoped_correction_head_is_covered_and_records_its_revision(db, monkeypatch):
    case = await make_case(db, monkeypatch, active_scope_revision=2)
    fact = await case.record(HEAD_A)
    assert fact.scope_revision == 2
    await case.tick()
    assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_hold_label_still_blocks_a_valid_acceptance():
    cases = ('pull', 'issue')
    for location in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                case = await make_case(db, monkeypatch, labels=[{"name": "review-hold"}])
                await case.record(HEAD_A)
                if location == "issue":
                    case.client.pull["labels"] = []
                    case.client.issue["labels"] = [{"name": "review-hold"}]
                await case.tick()
                assert case.client.merge_calls == 0 and "held for independent review" in case.item.status_note.lower()
                case.client.pull["labels"], case.client.issue["labels"] = [], []
                await case.tick()
                assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_acceptance_is_rechecked_at_the_merge_boundary(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    original = case.client.list_check_runs_for_ref

    async def racing(owner, repo, ref):
        await case.record(HEAD_A, verdict="changes_required")  # a negative review lands while checks are read
        return await original(owner, repo, ref)

    case.client.list_check_runs_for_ref = racing
    await case.tick()
    assert case.client.merge_calls == 0 and case.item.dispatch_status != "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_human_merge_policy_is_not_gated_by_acceptance(db, monkeypatch):
    scope = await _scope(db, merge_policy="human")
    item = await _item(db, scope, dispatch_status="ready_for_review", pr_number=5, last_verified_sha=HEAD_A,
                       dispatch_nonce="nonce-1")
    assert await acceptance.gate_note(db, scope, item, HEAD_A) is not None  # the helper reports the missing fact
    client = _HoldClient(check_runs=CI)
    client.pull["head"] = dict(client.pull["head"], sha=HEAD_A)
    await github_verification_service.process_scope(db, scope, client=client)
    assert client.merge_calls == 0  # human policy never auto-merges, with or without a fact


class FakeSession:
    """The authenticated Mail session the route receives; identity comes from it, never from the request body."""

    def __init__(self, member):
        self.member_id, self.team_slot_id, self.id = member.id, member.team_slot_id, 4242


def route_request(**overrides):
    from app.models.schemas import GithubHeadReviewCreate
    values = dict(dispatch_nonce="nonce-1", head_sha=HEAD_A, verdict="accepted", summary="Reviewed the exact head",
                  evidence_url=EVIDENCE)
    values.update(overrides)
    return GithubHeadReviewCreate(**values)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, "security"])
async def test_the_route_binds_the_authenticated_session_and_returns_the_fact(db, monkeypatch, kind):
    from app.api.v1 import agent_teams
    case = await make_case(db, monkeypatch)
    request = route_request(review_kind=kind) if kind else route_request()
    response = await agent_teams.record_github_head_review(case.item.id, request, FakeSession(case.verifier), db)
    assert response.reviewer_member_id == case.verifier.id and response.verdict == "accepted"
    assert response.head_sha == HEAD_A and response.pr_number == 5 and response.status == "active"
    assert response.review_kind == (kind or "general")
    await case.tick()
    assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("who,status,detail", [("owner", 403, "current_independent_reviewer_required"),
                                               ("stale", 409, "revision_review_head_changed"),
                                               ("anonymous", 401, "session_token_required"),
                                               ("unbound", 403, "session_not_slot_bound"),
                                               ("missing_item", 404, "work_item_not_found")])
async def test_the_route_maps_refusals_without_recording(db, monkeypatch, who, status, detail):
    from fastapi import HTTPException
    from app.api.v1 import agent_teams
    case = await make_case(db, monkeypatch)
    owner = (await db.execute(select(MailTeamMember).where(MailTeamMember.team_slot_id == case.item.owner_slot_id))).scalars().first()
    session = {"owner": FakeSession(owner), "anonymous": None}.get(who, FakeSession(case.verifier))
    if who == "unbound":
        session.team_slot_id = None
    item_id = 999999 if who == "missing_item" else case.item.id
    request = route_request(head_sha=HEAD_B) if who == "stale" else route_request()
    with pytest.raises(HTTPException) as refused:
        await agent_teams.record_github_head_review(item_id, request, session, db)
    assert refused.value.status_code == status and refused.value.detail == detail
    assert (await db.execute(select(GithubHeadReview))).scalars().all() == []


@pytest.mark.invariant
def test_the_request_schema_requires_an_explicit_valid_verdict():
    from pydantic import ValidationError
    from app.models.schemas import GithubHeadReviewCreate
    base = dict(dispatch_nonce="n", head_sha=HEAD_A, summary="s", evidence_url=EVIDENCE)
    for verdict in ("accepted", "changes_required"):
        assert GithubHeadReviewCreate(**base, verdict=verdict).verdict == verdict
    for verdict in ("", "ACCEPTED", "approve", "accepted ", None):
        with pytest.raises(ValidationError):
            GithubHeadReviewCreate(**base, verdict=verdict)
    with pytest.raises(ValidationError):
        GithubHeadReviewCreate(**base)
    with pytest.raises(ValidationError):
        GithubHeadReviewCreate(**{**base, "head_sha": "abc"}, verdict="accepted")
    with pytest.raises(ValidationError):
        GithubHeadReviewCreate(**base, verdict="accepted", review_kind="audit")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_acceptance_gate_runs_before_the_wait_for_checks(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    case.client.check_runs = [{"name": "ci", "status": "in_progress", "conclusion": None}]
    await case.tick()
    assert case.client.merge_calls == 0
    assert "Waiting for reviewer acceptance at aaaaaaa" in case.item.status_note
    assert case.item.merge_wait_started_at is None  # the check wait never started: the gate came first


# --- Review 5899212047: authority must be read fresh, at recording and at every merge boundary ------------------


@asynccontextmanager
async def _twin_database(tmp_path):
    """A file-backed database with two real connections: the case session and a second one that commits changes."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'twin.sqlite'}", connect_args={"timeout": 10})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as first:
            yield first, maker
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def twin(tmp_path):
    async with _twin_database(tmp_path) as pair:
        yield pair


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_concurrent_first_reviews_replay_at_the_same_head_and_kind(twin, monkeypatch):
    from app.services import github_review_causes

    db, maker = twin
    case = await make_case(db, monkeypatch)
    first_writing, second_writing = asyncio.Event(), asyncio.Event()
    snapshot = github_review_causes.snapshot_review_causes

    async def hold_first_writer(session, *args):
        if session is db:
            first_writing.set()
            await asyncio.wait_for(second_writing.wait(), timeout=5)
        return await snapshot(session, *args)

    monkeypatch.setattr(github_review_causes, "snapshot_review_causes", hold_first_writer)
    async with maker() as second:
        item = await second.get(GithubWorkItem, case.item.id)
        execute = second.execute

        async def observe_write(statement, *args, **kwargs):
            if isinstance(statement, Update):
                second_writing.set()
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(second, "execute", observe_write)

        async def record_second():
            await asyncio.wait_for(first_writing.wait(), timeout=5)
            return await acceptance.record_head_review(second, item, dispatch_nonce=item.dispatch_nonce,
                head_sha=HEAD_A, reviewer_member_id=case.verifier.id, verdict="accepted",
                summary="Reviewed the exact head", evidence_url=EVIDENCE, review_kind="security")

        first, replay = await asyncio.gather(case.record(HEAD_A, review_kind="security"), record_second())
    assert first.id == replay.id
    assert (await db.scalars(select(GithubHeadReview.id))).all() == [first.id]


async def elsewhere(maker, case, kind):
    """Commit one authority change through a second connection."""
    verifier_slot = case.verifier.team_slot_id
    async with maker() as other:
        if kind == "role":
            await other.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == verifier_slot).values(role="implementer"))
        elif kind == "disabled":
            await other.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == verifier_slot).values(enabled=False))
        elif kind == "replaced":
            other.add(MailTeamMember(identity_key=f"slot:replacement:{uuid.uuid4().hex}", repo_id="r", repo_path="/tmp/r", repo_name="r",
                display_name="V2", participant_kind="team_slot", team_preset_id=case.scope.preset_id,
                team_slot_id=verifier_slot))
        elif kind == "owner":
            await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == case.item.id).values(owner_slot_id=verifier_slot))
        elif kind == "leader":
            await other.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == case.scope.preset_id).values(leader_slot_id=verifier_slot))
        elif kind == "nonce":
            await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == case.item.id).values(dispatch_nonce="nonce-2"))
        elif kind == "superseded":
            await other.execute(update(GithubHeadReview).values(status="superseded"))
        await other.commit()


async def hold_loaded_authority(db, case):
    """A long-lived session keeps these objects in its identity map; hold strong references to them as it would."""
    return [await db.get(AgentTeamSlot, case.verifier.team_slot_id), await db.get(MailTeamMember, case.verifier.id),
            await db.get(AgentTeamPreset, case.scope.preset_id), await db.get(GithubWorkItem, case.item.id),
            *(await db.execute(select(GithubHeadReview))).scalars().all()]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_second_connection_revoking_the_authority_is_seen_by_the_merge_gate(tmp_path_factory):
    cases = ('role', 'disabled', 'replaced', 'owner', 'leader', 'superseded')
    for kind in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _twin_database(tmp_path) as twin:
                db, maker = twin
                case = await make_case(db, monkeypatch)
                await case.record(HEAD_A)
                held = await hold_loaded_authority(db, case)  # noqa: F841 - strong references keep the loaded rows cached
                await elsewhere(maker, case, kind)
                await case.tick()
                assert case.client.merge_calls == 0 and case.item.dispatch_status != "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_revocation_that_lands_during_the_check_read_stops_the_merge_boundary(tmp_path_factory):
    cases = ('role', 'disabled', 'replaced', 'owner', 'leader', 'superseded')
    for kind in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _twin_database(tmp_path) as twin:
                await _check_a_revocation_that_lands_during_the_check_read_stops_the_merge_boundary(
                    twin, monkeypatch, kind,
                )


async def _check_a_revocation_that_lands_during_the_check_read_stops_the_merge_boundary(twin, monkeypatch, kind):
    db, maker = twin
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    held = await hold_loaded_authority(db, case)  # noqa: F841
    original = case.client.list_check_runs_for_ref

    async def racing(owner, repo, ref):
        if not racing.done:
            racing.done = True
            await elsewhere(maker, case, kind)  # a second connection commits while the checks are read
        return await original(owner, repo, ref)

    racing.done = False

    case.client.list_check_runs_for_ref = racing
    await case.tick()
    assert case.client.merge_calls == 0 and case.item.dispatch_status != "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_unchanged_authority_still_merges_across_two_connections(twin, monkeypatch):
    db, maker = twin
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    await case.tick()
    assert case.item.dispatch_status == "merged"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('role', 'current_independent_reviewer_required'),
        ('disabled', 'current_independent_reviewer_required'),
        ('replaced', 'current_independent_reviewer_required'),
        ('owner', 'current_independent_reviewer_required'),
    ), id="reviewer"),
    pytest.param((('nonce', 'stale_revision_review'),), id="attempt"),
])
async def test_authority_that_changes_during_the_github_read_is_refused_before_a_fact_is_recorded(tmp_path_factory, cases):
    for kind, code in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _twin_database(tmp_path) as twin:
                await _check_authority_that_changes_during_the_github_read_is_refused_before_a_fact_is_recorded(
                    twin, monkeypatch, kind, code,
                )


async def _check_authority_that_changes_during_the_github_read_is_refused_before_a_fact_is_recorded(
    twin, monkeypatch, kind, code,
):
    db, maker = twin
    case = await make_case(db, monkeypatch)
    held = await hold_loaded_authority(db, case)  # noqa: F841

    async def racing_pull(*args, **kwargs):
        await elsewhere(maker, case, kind)  # the change lands while get_pull is outstanding
        return case.client.pull

    monkeypatch.setattr(github_client, "get_pull", racing_pull)
    with pytest.raises(GithubApprovalError, match=code):
        await case.record(HEAD_A)
    assert (await db.execute(select(GithubHeadReview))).scalars().all() == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_acceptance_in_a_new_context_cannot_authorize_the_operation_that_started_in_the_old_one(tmp_path_factory):
    """Review 5899405466: rebinding the item while checks are read must not let a fact from the new context merge the old PR."""
    cases = ('pr', 'nonce', 'scope')
    for kind in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _twin_database(tmp_path) as twin:
                await _check_an_acceptance_in_a_new_context_cannot_authorize_the_operation_that_started_in_the_old_one(
                    twin, monkeypatch, kind,
                )


async def _check_an_acceptance_in_a_new_context_cannot_authorize_the_operation_that_started_in_the_old_one(
    twin, monkeypatch, kind,
):
    db, maker = twin
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    original = case.client.list_check_runs_for_ref
    reviewer = case.verifier.id
    other_scope = await _scope(db, merge_policy="auto", repo_name="elsewhere")
    await db.commit()  # no open write transaction may block the second connection

    async def rebinding(owner, repo, ref):
        async with maker() as other:
            if kind == "scope":  # the item moves to another team scope while the old one's facts stay active
                await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == case.item.id)
                                    .values(scope_id=other_scope.id))
            else:
                await other.execute(update(GithubHeadReview).values(status="superseded"))
                values = {"pr_number": 6} if kind == "pr" else {"dispatch_nonce": "nonce-2"}
                await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == case.item.id).values(**values))
                other.add(GithubHeadReview(work_item_id=case.item.id, dispatch_nonce="nonce-2" if kind == "nonce" else "nonce-1",
                    pr_number=6 if kind == "pr" else 5, head_sha=HEAD_A, scope_revision=0, reviewer_member_id=reviewer,
                    verdict="accepted", summary="Accepted in the new context", evidence_url=EVIDENCE))
            await other.commit()
        return await original(owner, repo, ref)

    case.client.list_check_runs_for_ref = rebinding
    await case.tick()
    assert case.client.merge_calls == 0 and case.item.dispatch_status != "merged"
    assert "changed during verification" in case.item.status_note.lower()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_gate_reports_a_mismatch_between_the_operation_identity_and_the_item(twin, monkeypatch):
    db, maker = twin
    case = await make_case(db, monkeypatch)
    await case.record(HEAD_A)
    scope_id = case.scope.id
    assert await acceptance.gate_note(db, case.scope, case.item, HEAD_A, identity=(5, "nonce-1", scope_id)) is None
    for identity in ((6, "nonce-1", scope_id), (5, "other", scope_id), (5, "nonce-1", scope_id + 1)):
        note = await acceptance.gate_note(db, case.scope, case.item, HEAD_A, identity=identity)
        assert "changed during verification" in note.lower()


# --- #999: a reviewer reads only the binding it needs, through an authenticated route ---------

from tests.agent_teams.test_scope_amendments import healthy_attempt, submitted_attempt  # noqa: E402,F401

DEFAULT_CAUSE_BINDING = {"review_causes": list(DEFAULT_REVIEW_CAUSES), "blocking_reviews": []}
BINDING_KEYS = {"work_item_id", "pr_number", "dispatch_nonce", "active_scope_revision", "review_link_prefix",
                *DEFAULT_CAUSE_BINDING}


async def _binding(item_id, session, db):
    from app.api.v1 import agent_teams
    return (await agent_teams.get_github_review_binding(item_id, session, db)).model_dump()


async def _refused(item_id, session, db):
    from fastapi import HTTPException
    from app.api.v1 import agent_teams
    with pytest.raises(HTTPException) as refused:
        await agent_teams.get_github_review_binding(item_id, session, db)
    return refused.value.status_code, refused.value.detail


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_current_verifier_reads_exactly_the_review_binding(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    binding = await _binding(case.item.id, FakeSession(case.verifier), db)
    assert set(binding) == BINDING_KEYS
    assert binding == {"work_item_id": case.item.id, "pr_number": 5, "dispatch_nonce": "nonce-1",
                       "active_scope_revision": case.item.active_scope_revision,
                       "review_link_prefix": "https://github.com/o/r/pull/5#pullrequestreview-",
                       **DEFAULT_CAUSE_BINDING}
    # A link built from the binding is one a verdict accepts (#3520).
    fact = await case.record(HEAD_A, evidence_url=binding["review_link_prefix"] + "901")
    assert fact.evidence_url.endswith("#pullrequestreview-901")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_verifier_gets_the_current_first_plan_comparison(db, monkeypatch):
    case = await make_case(db, monkeypatch)
    item = case.item
    base = "b" * 40
    comparison = {"head_sha": HEAD_A, "base_sha": base, "in_scope": ["src/in.py"],
                  "approved_companions": ["tests/test_in.py"], "outside_scope": [],
                  "note": None}
    item.initial_paths_readiness = {"head": HEAD_A, "base": base, "comparison": comparison}
    item.verification_head_sha = HEAD_A
    await db.commit()
    session = FakeSession(case.verifier)
    binding = await _binding(item.id, session, db)
    assert set(binding) == BINDING_KEYS | {"initial_path_comparison"}
    assert binding["initial_path_comparison"] == comparison
    item.verification_head_sha = "c" * 40
    await db.commit()
    assert set(await _binding(item.id, session, db)) == BINDING_KEYS


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((
        ('owner', 403, 'current_independent_reviewer_required'),
        ('leader', 403, 'current_independent_reviewer_required'),
        ('builder', 403, 'current_independent_reviewer_required'),
        ('other_team_verifier', 403, 'current_independent_reviewer_required'),
        ('lost_role', 403, 'current_independent_reviewer_required'),
    ), id="reviewer_role"),
    pytest.param((('anonymous', 401, 'session_token_required'),), id="missing_session"),
    pytest.param((('unbound', 403, 'session_not_slot_bound'),), id="unbound_session"),
    pytest.param((('missing_item', 404, 'work_item_not_found'),), id="missing_item"),
    pytest.param((('no_pr', 409, 'review_binding_unavailable'),), id="unbound_pull"),
])
async def test_the_verifier_branch_refuses_everyone_else(cases):
    for who, status, detail in cases:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _database() as db:
                await _check_the_verifier_branch_refuses_everyone_else(db, monkeypatch, who, status, detail)


async def _check_the_verifier_branch_refuses_everyone_else(db, monkeypatch, who, status, detail):
    case = await make_case(db, monkeypatch)
    slots = {slot.display_name: slot for slot in (await db.execute(
        select(AgentTeamSlot).where(AgentTeamSlot.preset_id == case.scope.preset_id))).scalars().all()}

    async def member_of(name):
        return (await db.execute(select(MailTeamMember).where(
            MailTeamMember.team_slot_id == slots[name].id))).scalars().first()

    item_id, session = case.item.id, FakeSession(case.verifier)
    if who == "owner":
        session = FakeSession((await db.execute(select(MailTeamMember).where(
            MailTeamMember.team_slot_id == case.item.owner_slot_id))).scalars().first())
    elif who == "leader":
        session = FakeSession(await member_of("Leader"))
    elif who == "builder":
        _, builder = await slot_member(db, case.scope, role="builder", name="B9")
        session = FakeSession(builder)
    elif who == "other_team_verifier":
        other = await _scope(db, merge_policy="auto")
        _, stranger = await slot_member(db, other, role="verifier", name="V9")
        session = FakeSession(stranger)
    elif who == "lost_role":
        await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == case.verifier.team_slot_id)
                         .values(role="builder"))
        await db.commit()
    elif who == "anonymous":
        session = None
    elif who == "unbound":
        session.team_slot_id = None
    elif who == "missing_item":
        item_id = 999999
    elif who == "no_pr":
        case.item.pr_number = None
        await db.commit()
    assert await _refused(item_id, session, db) == (status, detail)


def _reviewer_session(a):
    from app.models.database import MailAgentSession
    return MailAgentSession(member_id=a.reviewer.id, provider="codex-cli", source="mcp",
        session_key="synthetic-binding-reviewer", cwd=str(a.repo), team_preset_id=a.preset.id,
        team_slot_id=a.reviewer.team_slot_id, mailbox_status="connected",
        capability_token_hash="synthetic-binding-token", bound_pane_pid=1004, bound_pane_proc_start="start-4")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_reviewer_named_on_the_current_watch_reads_exactly_the_binding(db, submitted_attempt):
    a = submitted_attempt
    binding = await _binding(a.item.id, _reviewer_session(a), db)
    assert binding == {"work_item_id": a.item.id, "pr_number": 5, "dispatch_nonce": a.item.dispatch_nonce,
                       "active_scope_revision": a.revision.revision,
                       "review_link_prefix": "https://github.com/o/approval/pull/5#pullrequestreview-", **DEFAULT_CAUSE_BINDING}
    assert "lease" not in str(binding) and a.workspace.lease_token not in str(binding)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((None,), id="matching"),
    pytest.param(('head', 'base'), id="stale_comparison"),
])
async def test_the_named_reviewer_gets_the_first_plan_comparison_only_for_the_observed_pull(tmp_path_factory, cases):
    for stale in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _amendment_database(tmp_path) as db:
                healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
                await _check_the_named_reviewer_gets_the_first_plan_comparison_only_for_the_observed_pull(
                    db, healthy_attempt, stale,
                )


async def _check_the_named_reviewer_gets_the_first_plan_comparison_only_for_the_observed_pull(
    db, healthy_attempt, stale,
):
    from app.services.factory_delivery_policy import effective_policy
    from app.services.github_ci_watch_service import _digest

    a = healthy_attempt
    item = a.item
    _, a.reviewer = await slot_member(db, a.scope, role="builder", name="Named reviewer")
    a.pull["base"]["sha"] = HEAD_B
    compared_head = HEAD_A if stale == "head" else a.head
    compared_base = "c" * 40 if stale == "base" else HEAD_B
    comparison = {"head_sha": compared_head, "base_sha": compared_base, "in_scope": ["src/base.py"],
                  "approved_companions": [], "outside_scope": [], "note": None}
    item.pr_number = 5
    item.dispatch_status = "verifying"
    item.verification_head_sha = compared_head
    item.initial_paths_readiness = {"head": compared_head, "base": compared_base, "comparison": comparison}
    db.add(GithubRequiredCheckWatch(
        work_item_id=item.id, dispatch_nonce=item.dispatch_nonce, scope_revision=0, pr_number=5,
        head_sha=a.head, owner_slot_id=item.owner_slot_id, reviewer_member_id=a.reviewer.id,
        policy_digest=_digest(effective_policy(item, a.scope)), checks=[],
        observed_at=item.created_at, changed_at=item.created_at,
    ))
    await db.commit()

    binding = await _binding(item.id, _reviewer_session(a), db)
    expected = {"work_item_id": item.id, "pr_number": 5, "dispatch_nonce": item.dispatch_nonce,
                "active_scope_revision": 0,
                "review_link_prefix": "https://github.com/o/approval/pull/5#pullrequestreview-", **DEFAULT_CAUSE_BINDING}
    if stale is None:
        expected["initial_path_comparison"] = comparison
    assert binding == expected


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param((('old_head', 403), ('stale_policy', 403)), id="watch_head_or_policy"),
    pytest.param((
        ('reassigned', 403),
        ('rebound', 403),
        ('disabled', 403),
        ('leader_named', 403),
        ('owner_named', 403),
    ), id="reviewer_binding"),
    pytest.param((('old_revision', 403), ('old_nonce', 403)), id="attempt"),
    pytest.param((
        ('read_fails', 409),
        ('pr_closed', 409),
        ('pr_merged', 409),
        ('other_ref', 409),
        ('other_repo', 409),
        ('no_pr', 409),
    ), id="unavailable_pull"),
    pytest.param((('owner_changes_during_read', 409),), id="concurrent_owner"),
])
async def test_the_named_reviewer_branch_fails_closed_on_anything_stale(tmp_path_factory, cases):
    for change, status in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _amendment_database(tmp_path) as db:
                healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
                submitted_attempt = await _make_submitted_attempt(db, healthy_attempt)
                await _check_the_named_reviewer_branch_fails_closed_on_anything_stale(
                    db, submitted_attempt, monkeypatch, change, status,
                )


async def _check_the_named_reviewer_branch_fails_closed_on_anything_stale(
    db, submitted_attempt, monkeypatch, change, status,
):
    from app.services.github_client import github_client as client
    a = submitted_attempt
    session = _reviewer_session(a)
    if change == "old_head":
        a.pull["head"] = dict(a.pull["head"], sha="c" * 40)
    elif change == "stale_policy":
        a.watch.policy_digest = "0" * 64
    elif change == "reassigned":
        a.watch.reviewer_member_id = a.leader.id
    elif change == "rebound":
        db.add(MailTeamMember(identity_key=f"reviewer2:{a.reviewer.team_slot_id}", repo_id="approval",
            repo_path=str(a.repo), repo_name="approval", display_name="Reviewer 2", participant_kind="team_slot",
            team_preset_id=a.preset.id, team_slot_id=a.reviewer.team_slot_id))
    elif change == "disabled":
        await db.execute(update(AgentTeamSlot).where(AgentTeamSlot.id == a.reviewer.team_slot_id).values(enabled=False))
    elif change == "leader_named":
        a.watch.reviewer_member_id = a.leader.id
        session = _reviewer_session(SimpleNamespace(reviewer=a.leader, repo=a.repo, preset=a.preset))
    elif change == "owner_named":
        a.watch.reviewer_member_id = a.owner.id
        session = _reviewer_session(SimpleNamespace(reviewer=a.owner, repo=a.repo, preset=a.preset))
    elif change == "old_revision":
        a.watch.scope_revision = a.revision.revision - 1
    elif change == "old_nonce":
        a.watch.dispatch_nonce = "old-nonce"
    elif change == "read_fails":
        monkeypatch.setattr(client, "get_pull", AsyncMock(side_effect=RuntimeError("github unavailable")))
    elif change == "pr_closed":
        a.pull["state"] = "closed"
    elif change == "pr_merged":
        a.pull["merged_at"] = "2026-11-17T00:00:00Z"
    elif change == "other_ref":
        a.pull["head"] = dict(a.pull["head"], ref="someone/else")
    elif change == "other_repo":
        a.pull["head"] = dict(a.pull["head"], repo={"full_name": "fork/approval"})
    elif change == "no_pr":
        a.item.pr_number = None
    elif change == "owner_changes_during_read":
        async def moving_pull(*_args, **_kwargs):
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == a.item.id)
                             .values(owner_slot_id=a.reviewer.team_slot_id))
            await db.commit()
            return a.pull
        monkeypatch.setattr(client, "get_pull", moving_pull)
    await db.commit()
    code, _detail = await _refused(a.item.id, session, db)
    assert code == status


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [
    pytest.param(('leader_is_now_the_caller', 'leader_moved'), id="leader"),
    pytest.param(('policy_changed', 'scope_disabled', 'autonomy_off'), id="scope_policy"),
    pytest.param(('lease_removed',), id="lost_lease"),
])
async def test_the_named_reviewer_authority_is_fenced_again_after_the_github_read(tmp_path_factory, cases):
    """#1027 review: what changes while the pull request is read must refuse, never return the binding."""
    for change in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _amendment_database(tmp_path) as db:
                healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
                submitted_attempt = await _make_submitted_attempt(db, healthy_attempt)
                await _check_the_named_reviewer_authority_is_fenced_again_after_the_github_read(
                    db, submitted_attempt, monkeypatch, change,
                )


async def _check_the_named_reviewer_authority_is_fenced_again_after_the_github_read(
    db, submitted_attempt, monkeypatch, change,
):
    from app.models.database import GithubWorkspace, TeamGithubScope
    from app.services.github_client import github_client as client
    a = submitted_attempt
    session = _reviewer_session(a)

    async def moving_pull(*_args, **_kwargs):
        if change == "leader_is_now_the_caller":
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == a.preset.id)
                             .values(leader_slot_id=a.reviewer.team_slot_id))
        elif change == "leader_moved":
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == a.preset.id)
                             .values(leader_slot_id=a.item.owner_slot_id))
        elif change == "policy_changed":
            await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == a.item.id)
                             .values(delivery_policy={"owner_contact": "native"}))
        elif change == "scope_disabled":
            await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == a.scope.id).values(enabled=False))
        elif change == "autonomy_off":
            await db.execute(update(AgentTeamPreset).where(AgentTeamPreset.id == a.preset.id)
                             .values(autonomy_enabled=False))
        else:
            await db.execute(update(GithubWorkspace).where(GithubWorkspace.id == a.workspace.id)
                             .values(leased_item_id=None, lease_token=None))
        await db.commit()
        return a.pull

    monkeypatch.setattr(client, "get_pull", moving_pull)
    code, detail = await _refused(a.item.id, session, db)
    assert (code, detail) in {(409, "review_binding_unavailable"), (403, "current_independent_reviewer_required")}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_observed_pull_request_is_bound_to_the_refreshed_repository_and_branch(tmp_path_factory):
    """#1027 review: a repository or branch change during the read must refuse, even with stale cached rows."""
    cases = ('scope_repo_renamed', 'scope_owner_renamed', 'head_ref_changed')
    for change in cases:
        tmp_path = tmp_path_factory.mktemp("scenario")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _amendment_database(tmp_path) as db:
                healthy_attempt = await _make_healthy_attempt(db, monkeypatch, tmp_path)
                submitted_attempt = await _make_submitted_attempt(db, healthy_attempt)
                await _check_the_observed_pull_request_is_bound_to_the_refreshed_repository_and_branch(
                    db, submitted_attempt, monkeypatch, change,
                )


async def _check_the_observed_pull_request_is_bound_to_the_refreshed_repository_and_branch(
    db, submitted_attempt, monkeypatch, change,
):
    from app.models.database import TeamGithubScope
    from app.services.github_client import github_client as client
    a = submitted_attempt
    session = _reviewer_session(a)

    async def moving_pull(*_args, **_kwargs):
        if change == "scope_repo_renamed":
            statement = update(TeamGithubScope).where(TeamGithubScope.id == a.scope.id).values(repo_name="renamed")
        elif change == "scope_owner_renamed":
            statement = update(TeamGithubScope).where(TeamGithubScope.id == a.scope.id).values(repo_owner="moved")
        else:
            statement = update(GithubWorkItem).where(GithubWorkItem.id == a.item.id).values(
                dispatch_head_ref="deck/slot-9/issue-9/elsewhere")
        await db.execute(statement.execution_options(synchronize_session=False))  # keep the cached value stale
        await db.commit()
        return a.pull

    monkeypatch.setattr(client, "get_pull", moving_pull)
    assert await _refused(a.item.id, session, db) == (409, "review_binding_unavailable")
