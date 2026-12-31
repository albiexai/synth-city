"""#941: the factory finds its own stuck states and silent background failures.

Four detectors open a finding, keep it while the condition lasts, and resolve it when it clears. Each opened finding
reaches the Supervisor once, in one transaction with the finding; /health reports it as degraded with reason codes.
Detection uses sessions of its own, against a file database here, so a second connection really is a second writer.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.database  # noqa: F401
from app.api.v1.agent_teams import _scope_response, reprobe_github_workspace
from app.api.v1.operations import list_operations_findings
from app.api.v1.router import health_check
from app.config import settings
from app.database import Base
from app.main import health as root_health
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, GithubApprovalRequest, GithubRequiredCheckWatch, GithubWorkItem, MailAgentSession, MailMessage,
    GithubWorkspace, HostLevel, MailReceipt, MailTeamMember, OperationsFinding, TeamGithubScope,
)
from app.services import github_dispatch_scheduler as scheduler_module
from app.services import operations_health_service as ops_module
from app.services.agent_team_supervisor_service import is_supervisor_message, supervisor_inbox
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.github_work_item_projection import _work_item_response
from app.services.github_verification_service import github_verification_service
from app.services.github_watcher_service import GithubWatcherService
from app.services.github_workspace_service import GithubWorkspaceResetError, github_workspace_service
from app.services.operations_health_service import (
    ADMISSION_MISSING, ASSIGNED_MEMBER_CANNOT_WAKE, ITEM_SKIPPED, MISSING_ADMISSION_POLLS, PLAN_ACK_MINUTES,
    POLL_ROLLED_BACK, SKIPPED_POLLS, VERIFYING_AFTER_MERGE,
    VERIFYING_AFTER_MERGE_MINUTES, HostStart, OperationsHealthService,
)
from tests.agent_teams.ready_round import ReadyClient
from tests.auth_clients import anonymous, emergency_key, gated_app, member


@pytest_asyncio.fixture
async def ops(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ops.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    service = OperationsHealthService()
    service._session = maker
    # The wired singleton (scheduler, watcher, /health) uses the same database and starts from empty counters.
    monkeypatch.setattr(ops_module.operations_health_service, "_session", maker)
    monkeypatch.setattr(ops_module.operations_health_service, "_skips", {})
    monkeypatch.setattr(ops_module.operations_health_service, "_missing", {})
    monkeypatch.setattr(ops_module.operations_health_service, "_assigned_unwakeable_since", {})
    monkeypatch.setattr(ops_module.operations_health_service, "_health_task", None, raising=False)
    monkeypatch.setattr(ops_module.operations_health_service, "_last_findings_reasons", (), raising=False)
    yield SimpleNamespace(maker=maker, service=service, engine=engine)
    await engine.dispose()


async def _seed(ops, *, supervisor=6, status="verifying", pr_number=5, age_minutes=VERIFYING_AFTER_MERGE_MINUTES + 1):
    async with ops.maker() as db:
        preset = AgentTeamPreset(name="T", description="", created_by="t", supervisor_actor_id=supervisor)
        db.add(preset)
        await db.flush()
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/tmp/r")
        db.add(scope)
        await db.flush()
        item = GithubWorkItem(
            scope_id=scope.id, issue_number=1, issue_title="x", issue_url="u", github_updated_at=datetime.utcnow(),
            dispatch_status=status, dispatch_head_ref="deck/slot-1/issue-1/attempt", dispatch_base_ref="origin/master",
            pr_number=pr_number, updated_at=datetime.utcnow() - timedelta(minutes=age_minutes))
        db.add(item)
        await db.commit()
        return SimpleNamespace(preset_id=preset.id, scope_id=scope.id, item_id=item.id)


class _Client:
    """A GitHub stand-in: every PR is merged (or not) with a merged_at the given minutes ago, unless numbers say otherwise."""

    def __init__(self, merged=True, error=None, merged_minutes_ago=60, with_merged_at=True, merged_numbers=None):
        self.merged, self.error, self.calls = merged, error, 0
        self.merged_minutes_ago, self.with_merged_at, self.merged_numbers = merged_minutes_ago, with_merged_at, merged_numbers
        self.read_numbers = []

    async def get_pull(self, owner, repo, number):
        self.calls += 1
        self.read_numbers.append(number)
        if self.error:
            raise self.error
        merged = self.merged if self.merged_numbers is None else number in self.merged_numbers
        pull = {"number": number, "merged": merged, "state": "closed" if merged else "open"}
        if merged and self.with_merged_at:
            stamp = datetime.utcnow() - timedelta(minutes=self.merged_minutes_ago)
            pull["merged_at"] = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        return pull


async def _findings(ops, kind=None, status=None):
    async with ops.maker() as db:
        query = select(OperationsFinding).order_by(OperationsFinding.id)
        if kind:
            query = query.where(OperationsFinding.kind == kind)
        if status:
            query = query.where(OperationsFinding.status == status)
        return list((await db.scalars(query)).all())


async def _notices(ops):
    async with ops.maker() as db:
        rows = (await db.scalars(select(MailMessage).order_by(MailMessage.id))).all()
        return [m for m in rows if (m.payload or {}).get("notice") == "operations_finding"]


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_summary_timeouts_open_a_team_finding_and_clear_after_recovery(ops, monkeypatch):
    from app.services import agent_team_summary_service as summary_module

    seeded = await _seed(ops)
    summary = summary_module.AgentTeamSummaryService()
    failure = TimeoutError("private timeout detail")
    clock = 0.0

    async def timed_out(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(summary, "summary", timed_out)
    monkeypatch.setattr(ops.service, "_summary_clock", lambda: clock)
    monkeypatch.setattr(summary_module, "operations_health_service", ops.service)
    async with ops.maker() as db:
        for index in range(10):
            clock = index * 20
            with pytest.raises(TimeoutError):
                await summary._shared_summary(db, seeded.preset_id, source="team")
            if index == 8:
                assert (await ops.service.health())["health"] == "ok"

    assert (await ops.service.health())["reasons"] == ["team_summary_overload"]
    (finding,) = await _findings(ops, "team_summary_overload", "open")
    assert finding.subject == f"team:{seeded.preset_id}"
    assert f"Team {seeded.preset_id}" in finding.detail
    assert "10 timeouts and 0 busy refusals" in finding.detail
    assert "team summary (10)" in finding.detail
    assert "Latest error: observation deadline exceeded" in finding.detail
    assert "private timeout detail" not in finding.detail
    assert len(await _notices(ops)) == 1

    clock = 190
    ops.service.note_team_summary_failure(seeded.preset_id, "work_item", "busy")
    clock = 200
    assert (await ops.service.health())["health"] == "degraded"
    (finding,) = await _findings(ops, "team_summary_overload", "open")
    assert "10 timeouts and 1 busy refusals" in finding.detail
    assert "work-item summary (1)" in finding.detail and "Latest error: observation busy" in finding.detail
    assert len(await _notices(ops)) == 1

    # The second failure leaves the five-minute window at 320. Ten minutes below threshold ends at 920.
    clock = 905
    assert (await ops.service.health())["health"] == "degraded"
    clock = 920
    assert (await ops.service.health())["health"] == "ok"
    assert len(await _findings(ops, "team_summary_overload", "resolved")) == 1


# ---- detector 1: still verifying after the PR merged ----

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verifying_after_merge_opens_one_finding_and_one_notice_and_resolves(ops):
    seeded = await _seed(ops)
    client = _Client(merged=True)
    for _ in range(4):  # repeated polls
        await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)

    [finding] = await _findings(ops, VERIFYING_AFTER_MERGE, "open")
    assert finding.subject == f"work_item:{seeded.item_id}" and finding.work_item_id == seeded.item_id
    assert finding.occurrences == 4 and finding.notified_at is not None
    assert str(seeded.item_id) in finding.detail and "PR #5" in finding.detail
    [notice] = await _notices(ops)
    assert notice.audience_type == "team_preset" and notice.payload["supervisor_actor_id"] == 6
    assert notice.payload["kind"] == VERIFYING_AFTER_MERGE and notice.payload["finding_id"] == finding.id

    async with ops.maker() as db:  # the item settles: the finding clears
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == seeded.item_id).values(dispatch_status="merged"))
        await db.commit()
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)
    assert await _findings(ops, status="open") == [] and len(await _findings(ops, status="resolved")) == 1

    async with ops.maker() as db:  # the same wedge again opens a new episode and tells the operator again
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == seeded.item_id).values(
            dispatch_status="verifying", updated_at=datetime.utcnow() - timedelta(hours=1)))
        await db.commit()
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)
    assert len(await _findings(ops, status="open")) == 1 and len(await _findings(ops)) == 2
    assert len(await _notices(ops)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["recent_merge", "not_merged", "unreadable_pr", "no_pr", "other_status", "no_merged_at"])
async def test_verifying_after_merge_stays_quiet_when_a_condition_is_not_met(ops, case):
    # An old updated_at proves nothing: only GitHub's merged_at starts the clock.
    seeded = await _seed(
        ops, age_minutes=600, pr_number=None if case == "no_pr" else 5,
        status="ready_for_review" if case == "other_status" else "verifying")
    client = _Client(
        merged=case != "not_merged", error=RuntimeError("down") if case == "unreadable_pr" else None,
        merged_minutes_ago=2 if case == "recent_merge" else 60, with_merged_at=case != "no_merged_at")
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)
    assert await _findings(ops) == [] and await _notices(ops) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_clock_starts_at_the_merge_not_at_the_items_last_change(ops):
    seeded = await _seed(ops, age_minutes=1)  # the item changed a minute ago; the PR merged long before
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", _Client(merged_minutes_ago=VERIFYING_AFTER_MERGE_MINUTES + 1))
    assert len(await _findings(ops, VERIFYING_AFTER_MERGE, "open")) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_merge_just_under_the_threshold_opens_nothing_yet(ops):
    seeded = await _seed(ops)
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", _Client(merged_minutes_ago=VERIFYING_AFTER_MERGE_MINUTES - 1))
    assert await _findings(ops) == []


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_merged_sweep_reads_at_most_eight_pull_requests_a_poll(ops):
    seeded = await _seed(ops)
    async with ops.maker() as db:
        for number in range(2, 14):
            db.add(GithubWorkItem(
                scope_id=seeded.scope_id, issue_number=number, issue_title="x", issue_url="u",
                github_updated_at=datetime.utcnow(), dispatch_status="verifying", pr_number=100 + number,
                dispatch_head_ref="h", dispatch_base_ref="origin/master", updated_at=datetime.utcnow() - timedelta(hours=1)))
        await db.commit()
    client = _Client(merged=True)
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)
    assert client.calls == 8


async def _add_items(ops, scope_id, numbers):
    async with ops.maker() as db:
        for number in numbers:
            db.add(GithubWorkItem(
                scope_id=scope_id, issue_number=number, issue_title="x", issue_url="u",
                github_updated_at=datetime.utcnow(), dispatch_status="verifying", pr_number=100 + number,
                dispatch_head_ref="h", dispatch_base_ref="origin/master", updated_at=datetime.utcnow()))
        await db.commit()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_merged_sweep_rotates_so_the_first_eight_cannot_starve_the_rest(ops):
    seeded = await _seed(ops, pr_number=None)  # the seeded item has no PR; the twelve below do
    await _add_items(ops, seeded.scope_id, range(2, 14))
    client = _Client(merged_numbers={113})  # only the LAST candidate's PR is merged
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)
    assert client.read_numbers == [102, 103, 104, 105, 106, 107, 108, 109] and await _findings(ops) == []
    await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", client)  # the next poll continues
    assert [f.subject for f in await _findings(ops, VERIFYING_AFTER_MERGE, "open")] == [
        f"work_item:{(await _item_ids(ops))[113]}"]
    assert set(client.read_numbers) == {100 + n for n in range(2, 14)}  # all twelve were read within two polls


async def _item_ids(ops):
    async with ops.maker() as db:
        return {pr: item_id for item_id, pr in (await db.execute(select(GithubWorkItem.id, GithubWorkItem.pr_number))).all()}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_sweep_cursors_are_kept_per_scope(ops):
    first = await _seed(ops, pr_number=None)
    async with ops.maker() as db:
        scope = TeamGithubScope(preset_id=first.preset_id, repo_owner="o", repo_name="other", repo_path="/tmp/o")
        db.add(scope)
        await db.commit()
        second_scope = scope.id
    await _add_items(ops, first.scope_id, range(2, 12))
    await _add_items(ops, second_scope, range(20, 24))
    client_a, client_b = _Client(merged_numbers=set()), _Client(merged_numbers=set())
    await ops.service.sweep_verifying_after_merge(first.scope_id, "o", "r", client_a)
    await ops.service.sweep_verifying_after_merge(second_scope, "o", "other", client_b)
    assert client_a.read_numbers == [102, 103, 104, 105, 106, 107, 108, 109]
    assert client_b.read_numbers == [120, 121, 122, 123]  # the second scope starts from its own beginning


# ---- detector 2: skipped by verification poll after poll ----

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_skipped_item_opens_a_finding_at_the_threshold_and_resolves_when_processed(ops):
    seeded = await _seed(ops)
    for _ in range(SKIPPED_POLLS - 1):
        await ops.service.record_verification_skips(seeded.scope_id, {seeded.item_id})
    assert await _findings(ops) == []  # below the threshold: nothing yet

    for _ in range(3):  # the threshold poll and later ones
        await ops.service.record_verification_skips(seeded.scope_id, {seeded.item_id})
    [finding] = await _findings(ops, ITEM_SKIPPED, "open")
    assert finding.work_item_id == seeded.item_id and len(await _notices(ops)) == 1

    await ops.service.record_verification_skips(seeded.scope_id, set())  # verification processed it again
    assert await _findings(ops, status="open") == []
    for _ in range(SKIPPED_POLLS - 1):  # the count starts again from zero
        await ops.service.record_verification_skips(seeded.scope_id, {seeded.item_id})
    assert await _findings(ops, status="open") == []
    await ops.service.record_verification_skips(seeded.scope_id, {seeded.item_id})
    assert len(await _findings(ops, status="open")) == 1 and len(await _notices(ops)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_alternating_scopes_each_reach_the_skip_threshold_and_do_not_reset_each_other(ops):
    first = await _seed(ops)
    async with ops.maker() as db:
        scope = TeamGithubScope(preset_id=first.preset_id, repo_owner="o", repo_name="other", repo_path="/tmp/o")
        db.add(scope)
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=2, issue_title="x", issue_url="u",
                              github_updated_at=datetime.utcnow(), dispatch_status="verifying")
        db.add(item)
        await db.commit()
        second_scope, second_item = scope.id, item.id
    for _ in range(SKIPPED_POLLS):  # the scopes are polled in turn; each skips its own item every time
        await ops.service.record_verification_skips(first.scope_id, {first.item_id})
        await ops.service.record_verification_skips(second_scope, {second_item})
    assert sorted(f.work_item_id for f in await _findings(ops, ITEM_SKIPPED, "open")) == sorted([first.item_id, second_item])
    assert len(await _notices(ops)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_one_scope_clearing_its_item_does_not_clear_another_scopes_count(ops):
    first = await _seed(ops)
    for _ in range(SKIPPED_POLLS - 1):
        await ops.service.record_verification_skips(first.scope_id, {first.item_id})
    await ops.service.record_verification_skips(first.scope_id + 1000, set())  # another scope's poll processed nothing
    await ops.service.record_verification_skips(first.scope_id, {first.item_id})
    assert len(await _findings(ops, ITEM_SKIPPED, "open")) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_verification_reports_the_items_it_skipped_in_each_poll(ops):
    async with ops.maker() as db:
        scope = await db.get(TeamGithubScope, (await _seed(ops)).scope_id)
        item = await db.scalar(select(GithubWorkItem))
        github_verification_service.skipped_item_ids = {999}
        await github_verification_service.process_scope(db, scope, client=_Client())
        assert github_verification_service.skipped_item_ids == set()  # reset at the start of each poll
        github_verification_service._log_inconsistent_once(item)
        github_verification_service._log_inconsistent_once(item)  # already logged once, still counted this poll
        assert github_verification_service.skipped_item_ids == {item.id}


# ---- detector 3: a ready issue with no work item ----

@pytest.mark.asyncio
async def test_a_labeled_issue_without_a_work_item_opens_a_finding_and_resolves_when_admitted(ops):
    seeded = await _seed(ops)
    for _ in range(MISSING_ADMISSION_POLLS - 1):
        await ops.service.record_admissions(seeded.scope_id, {1, 7})
    assert await _findings(ops) == []  # issue 1 has an item; issue 7 is not yet over the threshold

    for _ in range(3):
        await ops.service.record_admissions(seeded.scope_id, {1, 7})
    [finding] = await _findings(ops, ADMISSION_MISSING, "open")
    assert finding.subject == f"scope:{seeded.scope_id}:issue:7" and "#7" in finding.detail and len(await _notices(ops)) == 1

    async with ops.maker() as db:  # the admission finally lands
        db.add(GithubWorkItem(scope_id=seeded.scope_id, issue_number=7, issue_title="x", issue_url="u",
                              github_updated_at=datetime.utcnow(), dispatch_status="pending"))
        await db.commit()
    await ops.service.record_admissions(seeded.scope_id, {1, 7})
    assert await _findings(ops, status="open") == [] and len(await _findings(ops, status="resolved")) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_same_issue_number_in_two_scopes_opens_two_findings_and_two_notices(ops):
    first = await _seed(ops)
    async with ops.maker() as db:
        scope = TeamGithubScope(preset_id=first.preset_id, repo_owner="o", repo_name="other", repo_path="/tmp/o")
        db.add(scope)
        await db.commit()
        second = scope.id
    for _ in range(MISSING_ADMISSION_POLLS):
        await ops.service.record_admissions(first.scope_id, {9})
        await ops.service.record_admissions(second, {9})
    assert sorted(f.subject for f in await _findings(ops, ADMISSION_MISSING, "open")) == sorted(
        [f"scope:{first.scope_id}:issue:9", f"scope:{second}:issue:9"])
    assert len(await _notices(ops)) == 2
    async with ops.maker() as db:  # admitting it in one scope resolves only that scope's finding
        db.add(GithubWorkItem(scope_id=second, issue_number=9, issue_title="x", issue_url="u",
                              github_updated_at=datetime.utcnow(), dispatch_status="pending"))
        await db.commit()
    await ops.service.record_admissions(first.scope_id, {9})
    await ops.service.record_admissions(second, {9})
    assert [f.subject for f in await _findings(ops, ADMISSION_MISSING, "open")] == [f"scope:{first.scope_id}:issue:9"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_watcher_reports_what_it_listed_after_its_admissions_commit(ops, monkeypatch):
    seeded = await _seed(ops)
    watcher = GithubWatcherService()
    monkeypatch.setattr(watcher, "_upsert_item", _async_noop)  # an admission that never lands
    for name in ("_recheck_active_items", "_reconcile_closed_issues", "_reconcile_provisional_results"):
        monkeypatch.setattr(watcher, name, _async_noop)
    from app.services import github_watcher_service as watcher_module
    monkeypatch.setattr(watcher_module.github_dispatch_service, "promote_deferred_retries", _async_noop)
    monkeypatch.setattr(watcher_module, "resolve_upgrade_campaign", _async_noop)

    class Lister(ReadyClient):
        async def labeled(self, label):
            return [{"number": 7, "title": "x", "html_url": "u", "updated_at": "2026-11-15T00:00:00Z", "labels": [{"name": label}]}]

    async with ops.maker() as db:
        scope = await db.get(TeamGithubScope, seeded.scope_id)
        for _ in range(MISSING_ADMISSION_POLLS):
            await watcher.poll_scope(db, scope, Lister())
    assert [f.subject for f in await _findings(ops, ADMISSION_MISSING, "open")] == [f"scope:{seeded.scope_id}:issue:7"]


async def _async_noop(*args, **kwargs):
    return None


async def _seed_wake_member(db, preset_id, position, name, now, *, wake_enabled=True):
    slot = AgentTeamSlot(
        preset_id=preset_id, position=position, display_name=name, provider="codex-cli",
        repo_id="o/r", repo_path="/tmp/r", repo_name="r",
    )
    db.add(slot)
    await db.flush()
    member = MailTeamMember(
        identity_key=f"fixture:{position}", repo_id=slot.repo_id, repo_path=slot.repo_path, repo_name="r",
        display_name=name, participant_kind="team_slot", team_preset_id=preset_id, team_slot_id=slot.id,
    )
    db.add(member)
    await db.flush()
    common = dict(
        member_id=member.id, provider=slot.provider, pid=1000 + position,
        team_preset_id=preset_id, team_slot_id=slot.id, last_seen_at=now.replace(tzinfo=None),
    )
    db.add_all([
        MailAgentSession(source="observed", session_key=f"tmux:%{position}", pane_id=f"%{position}",
                         tmux_target=f"%{position}", mailbox_status="observed", **common),
        MailAgentSession(source="mcp", session_key=f"mcp:{position}", mailbox_status="connected",
                         wake_enabled=wake_enabled, capability_token_hash="fixture-hash",
                         bound_pane_pid=common["pid"], bound_pane_proc_start="123", **common),
    ])
    return member


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_expired_mail_heartbeat_alerts_for_sustained_assigned_work_and_then_resolves(ops, monkeypatch):
    from app.services import agent_status_service as status_module
    from app.services.agent_mail_service import MCP_HEARTBEAT_TTL_SECONDS, agent_mail_service
    from app.utils import peer_process

    seeded = await _seed(ops)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    elapsed = 0
    projection = status_module.agent_status_service
    monkeypatch.setattr(status_module, "utc_now", lambda: start + timedelta(seconds=elapsed))
    monkeypatch.setattr(ops.service, "_wake_clock", lambda: elapsed)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_: True)
    monkeypatch.setattr(agent_mail_service, "_pid_is_running", lambda _: True)
    first_head, next_head = "a" * 40, "b" * 40
    async with ops.maker() as db:
        members = [
            await _seed_wake_member(db, seeded.preset_id, position, name, start)
            for position, name in enumerate(("Owner", "Reviewer", "Unassigned"))
        ]
        owner, reviewer, unassigned = members
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.owner_slot_id = owner.team_slot_id
        item.dispatch_nonce = "fixture-attempt"
        item.verification_head_sha = first_head
        db.add_all([
            GithubRequiredCheckWatch(
                work_item_id=item.id, dispatch_nonce=item.dispatch_nonce, scope_revision=0, pr_number=item.pr_number,
                head_sha=head, owner_slot_id=owner.team_slot_id, policy_digest="fixture-policy",
                reviewer_member_id=member.id, observed_at=start.replace(tzinfo=None),
                changed_at=start.replace(tzinfo=None),
            )
            for head, member in ((first_head, reviewer), (next_head, unassigned))
        ])
        await db.commit()
        assert {s.wake_state for s in (await projection.for_members(db, members, activities={})).values()} == {"can_wake"}

    async def poll(seconds):
        nonlocal elapsed
        elapsed = seconds
        async with ops.maker() as db:
            await db.execute(update(MailAgentSession).where(MailAgentSession.source == "observed").values(
                last_seen_at=(start + timedelta(seconds=elapsed)).replace(tzinfo=None)))
            await db.commit()
        await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)

    expired = MCP_HEARTBEAT_TTL_SECONDS + 1
    await poll(expired)
    async with ops.maker() as db:
        statuses = await projection.for_members(db, members, activities={})
    assert {(status.wake_state, status.wake_reason) for status in statuses.values()} == {
        ("cannot_wake", "wake_target_unbound")}
    await poll(expired + 60)
    assert await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE) == []
    await poll(expired + 61)
    await poll(expired + 120)
    findings = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "open")
    assert {finding.subject for finding in findings} == {
        f"scope:{seeded.scope_id}:member:{member.id}" for member in (owner, reviewer)}
    assert all(finding.occurrences == 2 and "wake_target_unbound" in finding.detail for finding in findings)
    assert await ops.service.health() == {
        "health": "degraded", "reasons": [ASSIGNED_MEMBER_CANNOT_WAKE], "open_findings": 2}
    assert [notice.payload["supervisor_actor_id"] for notice in await _notices(ops)] == [6, 6]

    async with ops.maker() as db:
        await db.execute(update(MailAgentSession).where(
            MailAgentSession.member_id == owner.id, MailAgentSession.source == "mcp",
        ).values(last_seen_at=(start + timedelta(seconds=elapsed)).replace(tzinfo=None)))
        await db.commit()
    await poll(expired + 121)
    [reviewer_finding] = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "open")
    assert reviewer_finding.subject == f"scope:{seeded.scope_id}:member:{reviewer.id}"

    async with ops.maker() as db:
        db.add(MailTeamMember(
            identity_key="fixture:ambiguous-reviewer", repo_id=reviewer.repo_id, repo_path=reviewer.repo_path,
            repo_name=reviewer.repo_name, display_name="Second reviewer identity", participant_kind="team_slot",
            team_preset_id=seeded.preset_id, team_slot_id=reviewer.team_slot_id,
        ))
        await db.commit()
    await poll(expired + 182)
    [still_open] = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "open")
    assert (still_open.id, still_open.occurrences) == (reviewer_finding.id, reviewer_finding.occurrences)

    async with ops.maker() as db:
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.dispatch_status = "merged"
        await db.commit()
    await poll(expired + 183)
    assert len(await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "resolved")) == 2
    assert len(await _notices(ops)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "expected_findings"), [
    pytest.param("observation_unavailable", 0, id="unknown"),
    pytest.param("wake_opted_out", 1, id="opted-out"),
])
async def test_only_a_known_wake_refusal_alerts_for_an_assigned_member(ops, monkeypatch, reason, expected_findings):
    from app.services import agent_status_service as status_module
    from app.services.agent_mail_service import MailWakeError, agent_mail_service
    from app.utils import peer_process

    seeded = await _seed(ops, status="dispatched", pr_number=None)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    elapsed = 0
    monkeypatch.setattr(status_module, "utc_now", lambda: start + timedelta(seconds=elapsed))
    monkeypatch.setattr(ops.service, "_wake_clock", lambda: elapsed)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_: True)
    monkeypatch.setattr(agent_mail_service, "_pid_is_running", lambda *_: True)
    if reason == "observation_unavailable":
        def refuse_unknown_observation(*_args):
            raise MailWakeError("fixture_read_unavailable")

        monkeypatch.setattr(agent_mail_service, "_nudge_from_sessions", refuse_unknown_observation)

    async with ops.maker() as db:
        member = await _seed_wake_member(db, seeded.preset_id, 0, "Owner", start,
                                         wake_enabled=reason != "wake_opted_out")
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.owner_slot_id = member.team_slot_id
        await db.commit()
        status = (await status_module.agent_status_service.for_members(db, [member], activities={}))[member.id]
        assert (status.wake_state, status.wake_reason) == ("cannot_wake", reason)

    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    assert await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE) == []
    elapsed = 61
    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    findings = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "open")
    assert len(findings) == len(await _notices(ops)) == expected_findings
    assert all(finding.subject == f"scope:{seeded.scope_id}:member:{member.id}" and reason in finding.detail
               for finding in findings)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_replacement_owner_resolves_the_old_findings_without_alerting_on_the_old_member(ops, monkeypatch):
    from app.services import agent_status_service as status_module
    from app.services.agent_mail_service import agent_mail_service
    from app.utils import peer_process

    seeded = await _seed(ops, status="dispatched", pr_number=None)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    elapsed = 0
    monkeypatch.setattr(status_module, "utc_now", lambda: start + timedelta(seconds=elapsed))
    monkeypatch.setattr(ops.service, "_wake_clock", lambda: elapsed)
    monkeypatch.setattr(peer_process, "pane_is_alive", lambda *_: True)
    monkeypatch.setattr(agent_mail_service, "_pid_is_running", lambda *_: True)

    async with ops.maker() as db:
        previous = await _seed_wake_member(db, seeded.preset_id, 0, "Previous owner", start, wake_enabled=False)
        previous.updated_at = start.replace(tzinfo=None)
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.owner_slot_id = previous.team_slot_id
        await db.commit()
    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    elapsed = 61
    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    [old_finding] = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE, "open")
    assert old_finding.subject == f"scope:{seeded.scope_id}:member:{previous.id}"

    async with ops.maker() as db:
        observed_at = start + timedelta(seconds=elapsed)
        current = await _seed_wake_member(db, seeded.preset_id, 1, "Current owner", observed_at)
        # Keep the work item on its slot while its Mail identity changes.
        current.team_slot_id = previous.team_slot_id
        current.updated_at = observed_at.replace(tzinfo=None)
        await db.flush()
        await db.execute(update(MailAgentSession).where(MailAgentSession.member_id == current.id)
                         .values(team_slot_id=previous.team_slot_id))
        await db.commit()
        assert (await agent_mail_service._slot_member(db, previous.team_slot_id)).id == current.id
        [status] = (await status_module.agent_status_service.for_members(db, [current], activities={})).values()
        assert status.wake_state == "can_wake"

    elapsed = 62
    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    elapsed = 123
    await ops.service.record_assigned_mail_wakes(seeded.scope_id, interval_seconds=60)
    [finding] = await _findings(ops, ASSIGNED_MEMBER_CANNOT_WAKE)
    assert (finding.id, finding.status) == (old_finding.id, "resolved")
    assert len(await _notices(ops)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_disabled_workspace_alerts_once_and_resolves_after_reprobe(ops, monkeypatch):
    seeded = await _seed(ops)
    scope_id = seeded.scope_id
    workspace = GithubWorkspace(
        scope_id=scope_id, path="/fixture/dispatch-1", enabled=False,
        provision_error="reset failed --lease=fixture-one --lease fixture-two\r\nprivate file contents",
    )
    async with ops.maker() as db:
        db.add_all([
            workspace,
            GithubWorkspace(scope_id=scope_id, path="/fixture/disabled", enabled=False),
            GithubWorkspace(scope_id=scope_id, path="/fixture/transient", enabled=True, provision_error="fetch failed"),
            GithubWorkspace(scope_id=scope_id, path="/fixture/reserved", enabled=False, dispatchable=False,
                            provision_error="workspace_auto_provision_pending"),
        ])
        await db.commit()

    await ops.service.record_poll_success("o", "other")
    assert await _findings(ops) == []
    for _ in range(2):
        await ops.service.record_poll_success("o", "r")
    [finding] = await _findings(ops)
    assert finding.kind == "workspace_provision_failed" and finding.scope_id == scope_id
    assert finding.status == "open" and finding.occurrences == 2
    assert f"scope {scope_id}" in finding.detail and workspace.path in finding.detail
    assert "reset failed --lease=<redacted> --lease <redacted>" in finding.detail
    [notice] = await _notices(ops)
    assert is_supervisor_message(notice) and notice.payload["finding_id"] == finding.id
    assert notice.payload["detail"] == finding.detail
    for private in ("fixture-one", "fixture-two", "private file contents"):
        assert private not in finding.detail and private not in notice.body_markdown and private not in str(notice.payload)
    assert (await health_check())["reasons"] == [finding.kind]

    await ops.service.record_poll_success("o", "other")
    assert len(await _findings(ops, status="open")) == 1

    async def fail_reset(*args, **kwargs):
        raise GithubWorkspaceResetError("still disabled --lease=fixture-three\nsecond line", transient=False)

    monkeypatch.setattr(github_workspace_service, "reset_workspace", fail_reset)
    async with ops.maker() as db:
        with pytest.raises(HTTPException) as failure:
            await reprobe_github_workspace(scope_id, workspace.id, None, db)
        assert failure.value.status_code == 409
    [refreshed] = await _findings(ops)
    assert refreshed.id == finding.id and refreshed.status == "open"
    assert refreshed.detail.endswith("still disabled --lease=<redacted>")

    monkeypatch.setattr(github_workspace_service, "reset_workspace", _async_noop)
    async with ops.maker() as db:
        result = await reprobe_github_workspace(scope_id, workspace.id, None, db)
        assert result.lease_state == "available" and result.provision_error is None
    [resolved] = await _findings(ops)
    assert resolved.id == finding.id and resolved.status == "resolved" and resolved.resolved_at is not None
    assert (await health_check())["health"] == "ok"
    assert len(await _notices(ops)) == 1


# ---- detector 4: a poll whose writes were rolled back ----

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_failed_poll_opens_one_finding_with_no_error_text_and_a_good_poll_resolves_it(ops):
    await _seed(ops)
    error = RuntimeError("token ghp_secret in the message")
    for _ in range(3):
        await ops.service.record_poll_failure("o", "r", error)
    [finding] = await _findings(ops, POLL_ROLLED_BACK, "open")
    assert finding.subject == "repo:o/r" and finding.occurrences == 3
    assert "RuntimeError" in finding.detail and "ghp_secret" not in finding.detail  # the class name, never the text
    [notice] = await _notices(ops)
    assert "ghp_secret" not in notice.body_markdown and "ghp_secret" not in str(notice.payload)

    await ops.service.record_poll_success("o", "r")
    assert await _findings(ops, status="open") == []
    await ops.service.record_poll_failure("o", "r", error)
    assert len(await _findings(ops, status="open")) == 1 and len(await _notices(ops)) == 2  # a new episode


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_scheduler_job_records_a_failed_run_and_a_later_good_run(ops, monkeypatch, caplog):
    seeded = await _seed(ops)
    scheduler = GithubDispatchScheduler()
    monkeypatch.setattr(scheduler_module, "AsyncSessionLocal", ops.maker)
    monkeypatch.setattr(scheduler, "sync_jobs", _async_noop)
    outcome = {"fail": True}

    async def run_once(db, owner, repo, **kwargs):
        if outcome["fail"]:
            raise RuntimeError("closed issue broke the poll")

    monkeypatch.setattr(scheduler, "run_repo_once", run_once)
    with caplog.at_level(logging.ERROR):
        await scheduler.run_repo_job("o", "r")
    assert [f.kind for f in await _findings(ops, status="open")] == [POLL_ROLLED_BACK]
    outcome["fail"] = False
    await scheduler.run_repo_job("o", "r")
    assert await _findings(ops, status="open") == [] and seeded.scope_id


# ---- /health, the findings API, the Supervisor inbox ----

@pytest.mark.asyncio
async def test_health_reports_remaining_github_quota_and_the_reset_on_exhaustion(ops, monkeypatch):
    monkeypatch.setattr(settings, "github_token", "quota-test-health")
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(github_rate_limit_service, "_now", lambda: now)
    reset = int((now + timedelta(minutes=5)).timestamp())
    remaining = 7

    def handler(request):
        return httpx.Response(200 if remaining else 403, json=[], headers={
            "x-ratelimit-remaining": str(remaining), "x-ratelimit-reset": str(reset),
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http)
        await client.list_ready_issues("o", "r", "ready")
        assert await root_health() == {"status": "running"}  # with sign-in, the public body says no more
        healthy = await health_check()
        assert healthy["github_rate_limit"]["remaining"] == 7
        assert healthy["status"] == "ok"
        remaining = 0
        with pytest.raises(httpx.HTTPStatusError):
            await client.list_ready_issues("o", "r", "ready")

    assert await root_health() == {"status": "running"}
    body = await health_check()
    assert body["health"] == "degraded"
    assert body["reasons"] == ["github_rate_limited"]
    assert body["open_findings"] == 0
    assert body["github_rate_limit"]["remaining"] == 0
    assert datetime.fromisoformat(body["github_rate_limit"]["retry_at"]).timestamp() == reset
    assert "quota-test-health" not in str(body)

    seeded = await _seed(ops)
    async with ops.maker() as db:
        scope = await db.get(TeamGithubScope, seeded.scope_id)
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.status_note = "Awaiting exact-head review."
        assert _scope_response(scope).github_rate_limit.reason == "github_rate_limited"
        projection = _work_item_response(item, scope)
        assert projection.status_note.startswith("Awaiting exact-head review.")
        assert "github_rate_limited" in projection.status_note
        assert item.status_note == "Awaiting exact-head review."

        now += timedelta(minutes=5)
        assert (await health_check())["health"] == "ok"
        assert _scope_response(scope).github_rate_limit is None
        assert _work_item_response(item, scope).status_note == "Awaiting exact-head review."


@pytest.mark.asyncio
async def test_health_is_degraded_with_reason_codes_while_a_finding_is_open_and_keeps_its_status(ops):
    seeded = await _seed(ops)
    healthy = await health_check()
    assert healthy["status"] == "ok" and healthy["health"] == "ok" and healthy["reasons"] == []
    # The health body also reports the effective factory read limits.
    assert {"name", "version", "read_admission"} <= set(healthy)

    await ops.service.record_poll_failure("o", "r", RuntimeError("x"))
    await ops.service.record_admissions(seeded.scope_id, {9})
    await ops.service.record_admissions(seeded.scope_id, {9})
    await ops.service.record_admissions(seeded.scope_id, {9})
    degraded = await health_check()
    assert degraded["status"] == "ok"  # the deploy gate reads status; it must not change
    assert degraded["health"] == "degraded" and degraded["reasons"] == [ADMISSION_MISSING, POLL_ROLLED_BACK]
    assert degraded["open_findings"] == 2
    assert await root_health() == {"status": "running"}  # the findings need a signed-in caller

    await ops.service.record_poll_success("o", "r")
    assert (await health_check())["reasons"] == [ADMISSION_MISSING]


@pytest.mark.asyncio
async def test_health_still_answers_when_the_findings_cannot_be_read(ops, monkeypatch):
    def broken():
        raise RuntimeError("database is gone")

    monkeypatch.setattr(ops_module.operations_health_service, "_session", broken)
    body = await health_check()
    assert body["status"] == "ok"  # the status values never change
    assert body["health"] == "degraded"
    assert body["reasons"] == ["findings_unreadable"] and body["open_findings"] is None
    assert await root_health() == {"status": "running"}


@pytest.mark.asyncio
async def test_authorized_health_answers_during_real_database_lock(ops, monkeypatch):
    monkeypatch.setattr(ops_module, "HEALTH_READ_SECONDS", 0.05, raising=False)
    service = ops_module.operations_health_service
    await _seed(ops)
    await service.record_poll_failure("o", "r", RuntimeError("private detail"))
    assert (await health_check())["reasons"] == [POLL_ROLLED_BACK]
    with gated_app(ops.maker) as app:
        async with emergency_key(app) as caller, anonymous(app) as nobody, ops.engine.connect() as locked:
            await locked.exec_driver_sql("BEGIN EXCLUSIVE")
            try:
                root = await asyncio.wait_for(nobody.get("/health"), 1)
                assert root.json() == {"status": "running"}
                report = await asyncio.wait_for(caller.get("/api/v1/health"), 1)
                assert report.status_code == 200
                body = report.json()
                assert body["status"] == "ok" and body["health"] == "degraded"
                assert body["reasons"] == ["findings_unreadable", POLL_ROLLED_BACK]
                assert body["open_findings"] is None and "private detail" not in report.text
                assert (await nobody.get("/api/v1/health")).status_code == 401
            finally:
                await locked.rollback()
                pending = getattr(service, "_health_task", None)
                if pending is not None:
                    await asyncio.wait_for(pending, 5)
            await service.record_poll_success("o", "r")
            assert (await caller.get("/api/v1/health")).json()["health"] == "ok"


@pytest.mark.asyncio
async def test_two_authorized_health_reads_share_a_deliberately_blocked_query(ops, monkeypatch):
    monkeypatch.setattr(ops_module, "HEALTH_READ_SECONDS", 0.05, raising=False)
    service = ops_module.operations_health_service
    await _seed(ops)
    await service.record_poll_failure("o", "r", RuntimeError("fixture"))
    assert (await health_check())["reasons"] == [POLL_ROLLED_BACK]
    entered, finish = asyncio.Event(), asyncio.Event()
    original = service._findings_health
    calls = 0

    async def blocked():
        nonlocal calls
        calls += 1
        entered.set()
        await finish.wait()
        return await original()

    monkeypatch.setattr(service, "_findings_health", blocked)
    with gated_app(ops.maker) as app:
        async with ops.maker() as db, member(app, db) as caller:
            try:
                first = asyncio.create_task(caller.get("/api/v1/health"))
                await asyncio.wait_for(entered.wait(), 1)
                second = asyncio.create_task(caller.get("/api/v1/health"))
                for reply in await asyncio.wait_for(asyncio.gather(first, second), 1):
                    assert reply.status_code == 200
                    body = reply.json()
                    assert body["reasons"] == ["findings_unreadable", POLL_ROLLED_BACK]
                    assert body["open_findings"] is None
                assert calls == 1
            finally:
                finish.set()
                pending = getattr(service, "_health_task", None)
                if pending is not None:
                    await asyncio.wait_for(pending, 5)
            await service.record_poll_success("o", "r")
            assert (await caller.get("/api/v1/health")).json()["health"] == "ok"


@pytest.mark.asyncio
async def test_health_public_host_problem_requires_a_confirmed_level(ops, monkeypatch):
    from app.services.host_levels import Holds, host_levels

    memory = ("memory", "memory")
    disk = ("private-folder", "free_space")
    levels = {}
    held = {memory}
    monkeypatch.setattr(host_levels, "levels", lambda: levels)
    monkeypatch.setattr(host_levels, "holds", lambda: Holds(False, frozenset(held)))
    assert "host_problem" not in (await health_check())  # the immediate memory hold is not a red card
    levels[disk] = SimpleNamespace(level="warning")
    warning = await health_check()
    assert warning["host_problem"] == {"level": "warning", "holding": False}
    assert warning["reasons"] == ["host_warning"]
    levels[memory] = SimpleNamespace(level="critical")
    critical = await health_check()
    assert critical["host_problem"] == {"level": "critical", "holding": True}
    assert critical["reasons"] == ["host_critical", "host_warning"]
    assert "private-folder" not in str(critical)
    with gated_app(ops.maker) as app:
        async with ops.maker() as db, member(app, db) as caller:
            findings = await caller.get("/api/v1/health/findings")
            assert findings.status_code == 200
            assert findings.json()["host_problem"] == critical["host_problem"]
            assert "private-folder" not in findings.text

    def unavailable():
        raise RuntimeError("database is gone")

    monkeypatch.setattr(ops_module.operations_health_service, "_session", unavailable)
    unavailable_report = await health_check()
    assert unavailable_report["host_problem"] == critical["host_problem"]
    assert unavailable_report["reasons"] == ["findings_unreadable", "host_critical", "host_warning"]
    assert "private-folder" not in str(unavailable_report)
    assert await root_health() == {"status": "running"}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_an_initialized_database_that_lost_the_findings_table_is_unreadable_not_healthy(ops):
    """Only a database the application never initialized may be read as 'no findings'."""
    from sqlalchemy import text
    await _seed(ops)
    await ops.service.record_poll_failure("o", "r", RuntimeError("fixture"))
    assert (await ops.service.health())["health"] == "degraded"
    assert (await health_check())["reasons"] == [POLL_ROLLED_BACK]
    async with ops.engine.begin() as connection:
        await connection.execute(text("DROP TABLE operations_findings"))
    for body in (await ops.service.health(), await health_check()):
        assert body["health"] == "degraded" and body["reasons"] == ["findings_unreadable", POLL_ROLLED_BACK]
        assert body["open_findings"] is None
    assert await root_health() == {"status": "running"}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("present", [
    ["agent_team_presets"],                                 # V1's case: one application table, not github_work_items
    ["projects", "mail_messages", "team_github_scopes"],    # a few tables of a real schema
    ["github_work_items"],                                  # the table the first check looked for
])
async def test_any_application_table_without_the_findings_table_is_unreadable_not_healthy(tmp_path, monkeypatch, present):
    """A partial or broken schema is not a fresh database."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'partial.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: [Base.metadata.tables[name].create(sync) for name in present])
    monkeypatch.setattr(ops_module.operations_health_service, "_session", async_sessionmaker(engine, expire_on_commit=False))
    body = await health_check()
    assert body["health"] == "degraded" and body["reasons"] == ["findings_unreadable"]
    assert await root_health() == {"status": "running"}
    await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_database_with_only_tables_that_are_not_the_applications_counts_as_empty(tmp_path, monkeypatch):
    from sqlalchemy import text
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'foreign.db'}")
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE somebody_elses_table (id INTEGER)"))
    monkeypatch.setattr(ops_module.operations_health_service, "_session", async_sessionmaker(engine, expire_on_commit=False))
    body = await health_check()
    assert body["health"] == "ok" and body["reasons"] == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_store_that_does_not_exist_yet_is_not_a_finding_and_keeps_the_exact_shape(tmp_path, monkeypatch):
    """A database init_db has not touched has no findings; it must not degrade a fresh installation."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}")
    monkeypatch.setattr(ops_module.operations_health_service, "_session", async_sessionmaker(engine, expire_on_commit=False))
    body = await health_check()
    assert body["health"] == "ok" and body["reasons"] == [] and body["open_findings"] == 0
    assert set(body) == {"status", "health", "reasons", "open_findings", "name", "version", "read_admission"}
    assert await root_health() == {"status": "running"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_findings_api_lists_open_findings_first_then_recent_resolved(ops):
    seeded = await _seed(ops)
    await ops.service.record_poll_failure("o", "r", RuntimeError("x"))
    await ops.service.record_poll_success("o", "r")
    await ops.service.record_poll_failure("o", "r", RuntimeError("x"))
    for _ in range(MISSING_ADMISSION_POLLS):
        await ops.service.record_admissions(seeded.scope_id, {9})
    async with ops.maker() as db:
        listed = await list_operations_findings(limit=10, db=db)
    assert listed.health == "degraded" and listed.open_findings == 2
    assert [f.status for f in listed.findings] == ["open", "open", "resolved"]
    assert {f.kind for f in listed.findings} == {POLL_ROLLED_BACK, ADMISSION_MISSING}
    assert all(not hasattr(f, "payload") for f in listed.findings)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_the_bound_supervisor_sees_exactly_one_notice_per_finding_and_nobody_else_does(ops):
    seeded = await _seed(ops)
    for _ in range(3):
        await ops.service.record_poll_failure("o", "r", RuntimeError("x"))
    async with ops.maker() as db:
        seen = await supervisor_inbox(db, SimpleNamespace(id=6))
        assert [m.payload["kind"] for m in seen] == [POLL_ROLLED_BACK]
        with pytest.raises(PermissionError):
            await supervisor_inbox(db, SimpleNamespace(id=9))
        db.add(AgentTeamPreset(name="Other", description="", created_by="t", supervisor_actor_id=7))
        await db.commit()
        assert await supervisor_inbox(db, SimpleNamespace(id=7)) == []
        assert (await db.execute(select(func.count()).select_from(MailReceipt))).scalar_one() == 0  # no member receipts
    assert seeded.preset_id


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_no_notice_is_sent_without_a_bound_supervisor_but_the_finding_is_kept(ops):
    seeded = await _seed(ops, supervisor=None)
    await ops.service.record_admissions(seeded.scope_id, {9})
    await ops.service.record_admissions(seeded.scope_id, {9})
    await ops.service.record_admissions(seeded.scope_id, {9})
    findings = await _findings(ops, status="open")
    assert len(findings) == 2
    by_kind = {finding.kind: finding for finding in findings}
    assert by_kind[ADMISSION_MISSING].notified_at is None
    uncovered = by_kind[ops_module.SUPERVISOR_NOTICE_UNCOVERED]
    assert uncovered.subject == f"team:{seeded.preset_id}:operations_finding"
    assert f"Team {seeded.preset_id} has no Supervisor" in uncovered.detail
    assert uncovered.notified_at is None and await _notices(ops) == []


# ---- an approved plan that the builder has not acknowledged (#2776) ----

async def _seed_approved_plan(ops, *, approved_minutes_ago=PLAN_ACK_MINUTES + 1):
    seeded = await _seed(ops, status="dispatched", pr_number=None)
    async with ops.maker() as db:
        builder = await _seed_wake_member(db, seeded.preset_id, 1, "Builder", datetime.now(timezone.utc))
        leader = await _seed_wake_member(db, seeded.preset_id, 0, "Leader", datetime.now(timezone.utc))
        item = await db.get(GithubWorkItem, seeded.item_id)
        item.owner_slot_id, item.dispatch_nonce, item.approval_round_count = builder.team_slot_id, "attempt", 1
        request = GithubApprovalRequest(
            work_item_id=item.id, request_kind="initial_plan", dispatch_nonce="attempt", approval_round=1,
            owner_member_id=builder.id, leader_member_id=leader.id, request_fingerprint="f", status="approved",
            decided_at=datetime.utcnow() - timedelta(minutes=approved_minutes_ago))
        db.add(request)
        await db.commit()
        seeded.request_id, seeded.leader_slot_id = request.id, leader.team_slot_id
    return seeded


async def _change(ops, model, row_id, **values):
    async with ops.maker() as db:
        await db.execute(update(model).where(model.id == row_id).values(**values))
        await db.commit()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [
    pytest.param({"ack_received_at": datetime(2026, 12, 26)}, id="acknowledged"),
    pytest.param({"dispatch_nonce": "next-attempt"}, id="superseded-attempt"),
    pytest.param({"approval_round_count": 2}, id="superseded-round"),
])
async def test_an_approved_plan_without_an_acknowledgement_is_reported_until_it_ends(ops, ending):
    seeded = await _seed_approved_plan(ops)
    for _ in range(2):
        await ops.service.record_unacknowledged_plans(seeded.scope_id)

    [finding] = await _findings(ops, "plan_unacknowledged", "open")
    assert finding.work_item_id == seeded.item_id
    assert "issue #1" in finding.detail and "Builder" in finding.detail
    [notice] = await _notices(ops)
    assert is_supervisor_message(notice)

    await _change(ops, GithubWorkItem, seeded.item_id, **ending)
    await ops.service.record_unacknowledged_plans(seeded.scope_id)
    assert await _findings(ops, status="open") == []


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("table,values", [
    pytest.param("request", {"decided_at": datetime.utcnow()}, id="just-approved"),
    pytest.param("request", {"status": "rejected"}, id="not-approved"),
    pytest.param("request", {"request_kind": "scope_amendment"}, id="not-an-initial-plan"),
    pytest.param("item", {"ack_received_at": datetime(2026, 12, 26)}, id="acknowledged"),
    pytest.param("item", {"dispatch_nonce": "next-attempt"}, id="old-attempt"),
    pytest.param("item", {"approval_round_count": 2}, id="old-round"),
    pytest.param("item", {"pr_number": 5}, id="pull-request-open"),
    pytest.param("item", {"dispatch_status": "escalated"}, id="not-dispatched"),
    pytest.param("item", {"milestone_replaced_at": datetime(2026, 12, 26)}, id="replaced"),
    pytest.param("item", {"owner_slot_id": "leader"}, id="handed-over"),
])
async def test_no_stall_is_reported_when_a_condition_of_the_rule_is_not_met(ops, table, values):
    seeded = await _seed_approved_plan(ops)
    if values.get("owner_slot_id") == "leader":
        values = {"owner_slot_id": seeded.leader_slot_id}
    model, row_id = {"item": (GithubWorkItem, seeded.item_id),
                     "request": (GithubApprovalRequest, seeded.request_id)}[table]
    await _change(ops, model, row_id, **values)

    await ops.service.record_unacknowledged_plans(seeded.scope_id)
    assert await _findings(ops) == []


def _row(**overrides):
    base = dict(
        kind="message", audience_type="team_preset", audience_id="1", thread_root_id=None, sender_type="system",
        sender_member_id=None, sender_actor_id=None, recipient_member_id=None, subject="Operations finding",
        payload={"notice": "operations_finding", "finding_id": 3, "kind": POLL_ROLLED_BACK, "subject": "repo:o/r",
                 "detail": "A poll failed.", "supervisor_actor_id": 6})
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.invariant
def test_the_supervisor_recognizer_accepts_only_the_exact_notice_shape():
    assert is_supervisor_message(_row()) is True
    good = _row().payload
    for bad in (
        _row(payload={**good, "extra": 1}),
        _row(payload={k: v for k, v in good.items() if k != "detail"}),
        _row(payload={**good, "kind": "something_else"}),
        _row(payload={**good, "finding_id": 0}),
        _row(payload={**good, "finding_id": "3"}),
        _row(payload={**good, "supervisor_actor_id": True}),
        _row(payload={**good, "subject": ""}),
        _row(payload={**good, "notice": "other"}),
        _row(subject="Something else"),
        _row(sender_type="member"),
        _row(sender_actor_id=6),
        _row(recipient_member_id=4),
        _row(thread_root_id=2),
        _row(audience_type="work_item"),
        _row(kind="broadcast"),
    ):
        assert is_supervisor_message(bad) is False, bad.payload


# Whether the Supervisor sees the notice of each finding kind. A new kind needs a decision here (#3104).
SUPERVISOR_SEES = {
    "admission_missing": True,
    "assigned_member_cannot_wake": False,
    "campaign_finish_poll_failed": False,
    "dependency_base_mismatch": True,
    "dependency_links_unreadable": True,
    "dispatch_round_overdue": True,
    "host_critical": True,
    "host_warning": True,
    "installation_check_failed": False,
    "item_skipped": True,
    "plan_unacknowledged": True,
    "poll_rolled_back": True,
    "ready_list_unreadable": True,
    "recovery_merge_parent_mismatch": False,
    "repository_renamed": True,
    "supervisor_notice_uncovered": False,
    "team_summary_overload": False,
    "two_supervisors": False,
    "verifying_after_merge": True,
    "workspace_provision_failed": True,
}


@pytest.mark.invariant
def test_each_finding_kind_has_a_decision_about_its_supervisor_notice():
    kinds = {value for name, value in vars(ops_module).items()
             if name.isupper() and not name.startswith("_") and isinstance(value, str)}
    kinds -= {ops_module.NOTICE_SUBJECT, ops_module.INSTALLATION_CHECKS_UNKNOWN}  # neither opens a finding
    assert set(SUPERVISOR_SEES) == kinds
    payload = _row().payload
    assert {kind: is_supervisor_message(_row(payload={**payload, "kind": kind}))
            for kind in SUPERVISOR_SEES} == SUPERVISOR_SEES


# ---- the levels of the host (#3439) ----

def _level(level="warning", start=1):
    return HostStart(UUID(int=start), level, datetime(2026, 12, 31, 2, 0, 5, 678))


async def _teams(ops, *supervisors):
    async with ops.maker() as db:
        teams = [AgentTeamPreset(name=f"T{number}", created_by="t", supervisor_actor_id=supervisor)
                 for number, supervisor in enumerate(supervisors)]
        db.add_all(teams)
        await db.commit()
        return [str(team.id) for team in teams]


def _failing_commits(ops, monkeypatch, failing):
    """Every commit of the service fails while ``failing`` is not empty."""
    maker = ops.service._session

    def session():
        opened = maker()
        commit = opened.commit

        async def checked():
            if failing:
                raise _Boom("commit")
            await commit()

        opened.commit = checked
        return opened

    monkeypatch.setattr(ops.service, "_session", session)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_host_level_sends_one_message_for_each_team_with_a_supervisor(ops):
    first, second, third, _without = await _teams(ops, 6, 6, 7, None)

    for _ in range(3):
        await ops.service.record_host_levels([_level("critical")])

    finding, = await _findings(ops)  # and none about the team without a Supervisor
    assert (finding.kind, finding.status, finding.occurrences) == ("host_critical", "open", 3)
    assert finding.notified_at is not None
    notices = await _notices(ops)
    assert [(row.audience_id, row.payload["supervisor_actor_id"]) for row in notices] == [
        (first, 6), (second, 6), (third, 7)]
    assert len({row.delivery_key for row in notices}) == 3
    async with ops.maker() as db:
        for actor, teams in ((6, {first, second}), (7, {third})):
            seen = await supervisor_inbox(db, SimpleNamespace(id=actor))
            assert {row.audience_id for row in seen} == teams and len(seen) == len(teams)
    health = await ops.service.health()  # without a layout file
    assert (health["health"], health["reasons"]) == ("degraded", ["host_critical"])


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_each_start_of_a_host_level_is_told_once(ops):
    """All starts have the same clock time. Only their IDs differ."""
    await _teams(ops, 6)
    rounds = [
        ([_level()], 1), ([_level()], 1),  # it goes on
        ([_level("critical", 2)], 2), ([], 2),
        ([_level(start=3)], 3),  # it ended and starts again, and the clock shows the old time
        ([_level(start=3), _level(start=4)], 4), ([_level(start=4)], 4),  # two in one reading, one ends
        ([_level(start=4), _level("critical", 4)], 5),  # the level counts, also with one ID
        ([_level(start=4), _level("critical", 4), _level("normal", 5)], 5),
    ]
    for levels, messages in rounds:
        await ops.service.record_host_levels(levels)
        assert len({row.delivery_key for row in await _notices(ops)}) == messages
        assert {(row.kind, row.subject) for row in await _findings(ops, status="open")} == {
            (f"host_{row.level}", f"host:{row.start_id}") for row in levels if row.level != "normal"}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_new_controller_during_a_host_level_sends_nothing_again(ops):
    await _teams(ops, 6)
    async with ops.maker() as db:
        db.add_all([HostLevel(factory_id=UUID(int=7), source_key=source, reason="free_space", level="critical",
                              started_at=datetime(2026, 12, 31, 2)) for source in ("one", "two")])
        await db.commit()

    async def stored():
        async with ops.maker() as db:
            return [HostStart(row.start_id, row.level, row.started_at) for row in await db.scalars(select(HostLevel))]

    await ops.service.record_host_levels(await stored())
    restarted = OperationsHealthService()
    restarted._session = ops.maker

    await restarted.record_host_levels(await stored())
    await restarted.record_host_levels([])  # a caller that did not know the levels yet
    await restarted.record_host_levels(await stored())

    assert len(await _notices(ops)) == 2
    assert [row.status for row in await _findings(ops)] == ["resolved", "resolved", "open", "open"]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", [
    HostLevel(), *(_level(start=8)._replace(**{field: value}) for field, value in [
        ("start_id", None), ("start_id", "wrong-4711"), ("started_at", None),
        ("level", None), ("level", "unknown"), ("level", "critcal-4711")])])
@pytest.mark.parametrize("end", [[], [_level("normal", 8)]])
async def test_a_wrong_host_level_does_not_reach_the_caller(ops, wrong, end, caplog, monkeypatch):
    await _teams(ops, 6)
    failing = []
    _failing_commits(ops, monkeypatch, failing)
    await ops.service.record_host_levels([_level("critical", 8)])
    failing.append(True)
    await ops.service.record_host_levels([_level("critical", 8), _level(start=9)])  # 9 waits for the database
    failing.clear()
    caplog.clear()

    for levels in ([wrong], [_level(start=10), wrong]):
        await ops.service.record_host_levels(levels)
        assert [(row.kind, row.status) for row in await _findings(ops)] == [("host_critical", "open")]
        assert (await ops.service.health())["health"] == "degraded" and len(await _notices(ops)) == 1
    assert caplog.text.count("operations detection failed (levels of the host)") == 2
    assert "4711" not in caplog.text and "unknown'" not in caplog.text

    await ops.service.record_host_levels([_level("critical", 8)])  # 9 is told now, 10 was never accepted
    assert [(row.kind, row.status) for row in await _findings(ops)] == [
        ("host_critical", "open"), ("host_warning", "resolved")]
    assert len(await _notices(ops)) == 2
    await ops.service.record_host_levels(end)
    assert (await ops.service.health())["health"] == "ok" and len(await _notices(ops)) == 2


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["message", "commit"])
@pytest.mark.parametrize("ended", [False, True])
async def test_a_host_message_that_could_not_be_stored_is_sent_later(ops, monkeypatch, boundary, ended):
    await _teams(ops, 6, 7)
    failing = [True]
    if boundary == "commit":
        _failing_commits(ops, monkeypatch, failing)
    else:
        def second_message(_mapper, _connection, row):
            if failing and row.audience_id == "2":
                raise _Boom("message")

        event.listen(MailMessage, "before_insert", second_message)
    try:
        await ops.service.record_host_levels([_level("critical")])
        present = [] if ended else [_level("critical")]
        await ops.service.record_host_levels(present)
        assert await _findings(ops) == [] and await _notices(ops) == []  # nothing half stored

        failing.clear()
        await ops.service.record_host_levels(present)
        await ops.service.record_host_levels(present)
    finally:
        if boundary == "message":
            event.remove(MailMessage, "before_insert", second_message)

    finding, = await _findings(ops)
    assert finding.status == ("resolved" if ended else "open")
    notices = await _notices(ops)
    assert [row.audience_id for row in notices] == ["1", "2"]
    assert all("2026-12-31 02:00 UTC" in row.body_markdown for row in notices)
    assert all(("has ended" in row.body_markdown) is ended for row in notices)
    assert all(("stays open" in row.body_markdown) is not ended for row in notices)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_member_sees_no_folder_and_no_number_of_a_host_level(ops):
    await _teams(ops, 6)
    await ops_module.operations_health_service.record_host_levels([_level("critical")])

    with gated_app(ops.maker) as app:
        async with ops.maker() as db, member(app, db) as caller:
            for path in ("/api/v1/health/findings", "/api/v1/agent-mail/messages", "/api/v1/health"):
                answer = await caller.get(path)
                assert answer.status_code == 200 and "host_critical" in answer.text
            finding, = (await caller.get("/api/v1/health/findings")).json()["findings"]
            assert finding["subject"] == f"host:{UUID(int=1)}"
            assert finding["detail"] == ("The computer of the factory has a problem at the level critical since "
                                         "2026-12-31 02:00 UTC. An admin must look at it.")


# ---- atomicity and isolation ----

class _Boom(RuntimeError):
    pass


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["notice_row", "commit"])
async def test_a_failure_while_opening_leaves_no_finding_and_the_next_poll_opens_it_once(ops, monkeypatch, boundary):
    seeded = await _seed(ops)
    service = ops.service
    armed = {"left": 1}
    if boundary == "notice_row":
        original = service._add_operator_notice

        async def failing(*args, **kwargs):
            if armed["left"]:
                armed["left"] = 0
                raise _Boom("notice row")
            return await original(*args, **kwargs)

        monkeypatch.setattr(service, "_add_operator_notice", failing)
    else:
        real_maker = service._session

        def flaky_session():
            session = real_maker()
            real_commit = session.commit

            async def commit():
                if armed["left"]:
                    armed["left"] = 0
                    raise _Boom("commit")
                return await real_commit()

            session.commit = commit
            return session

        monkeypatch.setattr(service, "_session", flaky_session)

    await service.record_admissions(seeded.scope_id, {9})
    await service.record_admissions(seeded.scope_id, {9})
    await service.record_admissions(seeded.scope_id, {9})  # the failing attempt: swallowed, logged, nothing half-done
    assert await _findings(ops) == [] and await _notices(ops) == []

    await service.record_admissions(seeded.scope_id, {9})  # the next poll succeeds
    await service.record_admissions(seeded.scope_id, {9})
    assert len(await _findings(ops, status="open")) == 1 and len(await _notices(ops)) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_detection_failures_never_reach_the_caller(ops, monkeypatch, caplog):
    seeded = await _seed(ops)

    def broken():
        raise RuntimeError("database is gone")

    monkeypatch.setattr(ops.service, "_session", broken)
    with caplog.at_level(logging.WARNING):
        await ops.service.sweep_verifying_after_merge(seeded.scope_id, "o", "r", _Client())
        await ops.service.record_verification_skips(seeded.scope_id, {1})
        await ops.service.record_admissions(seeded.scope_id, {1})
        await ops.service.record_poll_failure("o", "r", RuntimeError("x"))
        await ops.service.record_poll_success("o", "r")
    assert len([r for r in caplog.records if "operations detection failed" in r.getMessage()]) == 5


@pytest.mark.asyncio
async def test_detection_does_not_wait_on_the_polls_own_open_transaction(ops):
    """The poll's session may hold the write lock; detection runs after its commit, in its own session."""
    seeded = await _seed(ops)
    async with ops.maker() as caller:
        await caller.execute(update(GithubWorkItem).where(GithubWorkItem.id == seeded.item_id).values(issue_title="y"))
        await caller.commit()  # the scheduler commits before it calls detection
        await ops.service.record_admissions(seeded.scope_id, {9})
    assert await _findings(ops) == []


# ---- #1080: a skipped verifying item clears both findings on its own once its PR merges ----

@pytest.mark.invariant
@pytest.mark.asyncio
async def test_a_skipped_item_whose_pr_merges_settles_and_both_findings_clear_on_their_own(ops):
    from tests.agent_teams.test_github_verification_service import (
        _Client as _PullClient, _implementation_revision, _item, _owner, _scope,
    )
    async with ops.maker() as db:
        scope = await _scope(db)
        slot, member = await _owner(db, scope)
        item = await _item(db, scope, dispatch_status="verifying", pr_number=5, owner_slot_id=slot.id,
                           dispatch_nonce="attempt-1", active_scope_revision=1, attempt_phase="implementation",
                           ack_received_at=datetime.utcnow())
        revision, _workspace = await _implementation_revision(db, scope, item, slot, member, status="submitted")
        revision.status = "completed"  # WI190's shape: completed, but not a positive settlement (no completed time)
        revision.completed_at = None
        await db.commit()
        scope_id, item_id, preset_id = scope.id, item.id, scope.preset_id
    client = _PullClient()
    client.pull.update(state="open", merged=False, merged_at=None)

    async def poll():
        async with ops.maker() as db:
            await github_verification_service.process_scope(db, await db.get(TeamGithubScope, scope_id), client=client)
        await ops.service.record_verification_skips(scope_id, set(github_verification_service.skipped_item_ids))
        await ops.service.sweep_verifying_after_merge(scope_id, "o", "r", client)

    for _ in range(SKIPPED_POLLS):  # an open PR: the item is genuinely stuck and skipped poll after poll
        await poll()
    assert [f.work_item_id for f in await _findings(ops, ITEM_SKIPPED, "open")] == [item_id]

    client.pull.update(state="closed", merged=True, merged_at="2026-11-14T04:12:07Z")  # merged at its submitted head
    await ops.service.sweep_verifying_after_merge(scope_id, "o", "r", client)
    assert [f.work_item_id for f in await _findings(ops, VERIFYING_AFTER_MERGE, "open")] == [item_id]

    await poll()  # the next poll settles the merge, and both findings resolve with no operator action
    async with ops.maker() as db:
        assert await db.scalar(select(GithubWorkItem.dispatch_status).where(GithubWorkItem.id == item_id)) == "merged"
    [uncovered] = await _findings(ops, status="open")
    assert uncovered.kind == ops_module.SUPERVISOR_NOTICE_UNCOVERED
    assert uncovered.subject == f"team:{preset_id}:operations_finding"
    assert {f.kind for f in await _findings(ops, status="resolved")} == {ITEM_SKIPPED, VERIFYING_AFTER_MERGE}
