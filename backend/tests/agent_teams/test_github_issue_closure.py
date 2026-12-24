"""Post-merge issue closure uses only committed and still-eligible work."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import AgentTeamPreset, GithubIssueClosure, GithubWorkItem, TeamGithubScope
from app.services.github_client import GithubClientResponseError
from app.services.github_verification_service import github_verification_service

MERGED_AT = datetime(2026, 11, 26, 7, tzinfo=timezone.utc)
MISSING = object()
UNUSABLE_REASONS = {"missing": MISSING, "not text": 7, "unknown": "new"}


@asynccontextmanager
async def _closure_job(tmp_path, monkeypatch):
    from app.services import github_issue_closure_service

    monkeypatch.setattr(github_issue_closure_service, "hold_code", lambda: None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'issue-closure.db'}")

    # An explicit BEGIN keeps one snapshot until the transaction ends. The driver's default hides an open read.
    @event.listens_for(engine.sync_engine, "connect")
    def use_wal(connection, _):
        connection.isolation_level = None
        connection.execute("PRAGMA journal_mode=WAL")

    @event.listens_for(engine.sync_engine, "begin")
    def begin(connection):
        connection.exec_driver_sql("BEGIN")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        preset = AgentTeamPreset(name="Closure", autonomy_enabled=True)
        db.add(preset)
        await db.flush()
        scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name="r", repo_path="/fixture",
            enabled=True, merge_policy="auto", github_auth_mode="ambient")
        db.add(scope)
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=94, issue_title="Closure fixture",
            issue_url="https://github.com/o/r/issues/94", github_updated_at=datetime.utcnow(),
            dispatch_status="verifying", issue_type="code", pr_number=5)
        db.add(item)
        await db.flush()
        await github_verification_service._mark_merged_with_fact(db, item, {"number": 5}, source="closure-test")
        scope_id, item_id = scope.id, item.id
    try:
        yield sessions, scope_id, item_id
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def job(tmp_path, monkeypatch):
    async with _closure_job(tmp_path, monkeypatch) as closure:
        yield closure


class Github:
    def __init__(self, *, lose=None):
        self.issue_state = "open"
        self.state_reason = None
        self.reopened_at = None  # an exception stands for a failed read
        self.reads = 0
        self.comments = []
        self.closed = 0
        self.lose = lose
        self.post_started = None
        self.allow_post = None
        self.sessions = []

    def outside_transaction(self):
        assert not any(db.in_transaction() for db in self.sessions), "GitHub was called inside a transaction"

    async def get_issue(self, owner, repo, number):
        self.outside_transaction()
        assert (owner, repo, number) == ("o", "r", 94)
        self.reads += 1
        reason = {} if self.state_reason is MISSING else {"state_reason": self.state_reason}
        return {"number": number, "state": self.issue_state, **reason}

    async def last_reopened_at(self, owner, repo, number):
        self.outside_transaction()
        assert (owner, repo, number) == ("o", "r", 94)
        if isinstance(self.reopened_at, Exception):
            raise self.reopened_at
        return self.reopened_at

    def reopen(self, at, reason="reopened"):
        self.issue_state, self.state_reason, self.reopened_at = "open", reason, at

    async def get_pull(self, owner, repo, number):
        self.outside_transaction()
        assert (owner, repo, number) == ("o", "r", 5)
        return {"number": 5, "state": "closed", "merged": True, "merged_at": "2026-11-26T07:00:00Z",
            "merge_commit_sha": "a" * 40, "base": {"repo": {"full_name": "o/r"}}}

    async def list_issue_comments(self, owner, repo, number, *, since):
        self.outside_transaction()
        assert since == "2026-11-26T06:59:59Z"
        return list(self.comments)

    async def create_issue_comment(self, owner, repo, number, body):
        self.outside_transaction()
        if self.post_started is not None:
            self.post_started.set()
            await self.allow_post.wait()
        self.comments.append({"body": body})
        if self.lose == "comment":
            raise httpx.ReadTimeout("Fixture lost the comment response")
        return {"id": 1, "body": body}

    async def close_issue(self, owner, repo, number):
        self.outside_transaction()
        self.closed += 1
        self.issue_state, self.state_reason = "closed", "completed"
        if self.lose == "close":
            raise httpx.ReadTimeout("Fixture lost the close response")


async def poll(sessions, scope_id, client):
    from app.services.github_issue_closure_service import process_issue_closures

    async with sessions() as db:
        client.sessions.append(db)
        await process_issue_closures(db, scope_id, client)


async def poll_when_due(job, client):
    """Run one poll after the retry delay. Return whether the job is complete."""
    sessions, scope_id, item_id = job
    async with sessions.begin() as db:
        await db.execute(update(GithubIssueClosure).where(GithubIssueClosure.work_item_id == item_id)
            .values(next_attempt_at=datetime.utcnow() - timedelta(seconds=1)))
    await poll(sessions, scope_id, client)
    async with sessions() as db:
        return (await db.get(GithubIssueClosure, item_id)).completed_at is not None


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_lost_response_and_next_poll_cannot_duplicate_remote_writes(tmp_path_factory):
    for lost_response in ["comment", "close"]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _closure_job(tmp_path_factory.mktemp("issue-closure"), monkeypatch) as job:
                await _assert_lost_response_and_next_poll_cannot_duplicate_remote_writes(job, lost_response)


async def _assert_lost_response_and_next_poll_cannot_duplicate_remote_writes(job, lost_response):
    sessions, scope_id, item_id = job
    remote = Github(lose=lost_response)
    await poll(sessions, scope_id, remote)
    assert len(remote.comments) == 1
    assert remote.closed == int(lost_response == "close")
    # One immediate poll leaves the claim's retry delay in place.
    remote.lose = None
    await poll(sessions, scope_id, remote)
    assert remote.closed == int(lost_response == "close")
    async with sessions.begin() as db:
        await db.execute(update(GithubIssueClosure).where(GithubIssueClosure.work_item_id == item_id)
            .values(next_attempt_at=datetime.utcnow() - timedelta(seconds=1)))
    await poll(sessions, scope_id, remote)
    await poll(sessions, scope_id, remote)
    assert len(remote.comments) == remote.closed == 1
    async with sessions() as db:
        assert (await db.get(GithubIssueClosure, item_id)).completed_at is not None


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_repeated_merge_record_preserves_completed_closure(job):
    sessions, scope_id, item_id = job
    remote = Github()
    await poll(sessions, scope_id, remote)

    async with sessions.begin() as db:
        closure = await db.get(GithubIssueClosure, item_id)
        assert closure.completed_at is not None
        completed_at, next_attempt_at = closure.completed_at, closure.next_attempt_at
        item = await db.get(GithubWorkItem, item_id)
        await github_verification_service._mark_merged_with_fact(db, item, {"number": 5}, source="closure-test")
        await db.flush()
        assert (closure.completed_at, closure.next_attempt_at) == (completed_at, next_attempt_at)

    await poll(sessions, scope_id, remote)
    assert len(remote.comments) == remote.closed == 1


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_another_poll_cannot_write_while_first_poll_owns_the_claim(job):
    sessions, scope_id, _ = job
    remote = Github()
    remote.post_started, remote.allow_post = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(poll(sessions, scope_id, remote))
    try:
        await asyncio.wait_for(remote.post_started.wait(), timeout=3)
        await asyncio.wait_for(poll(sessions, scope_id, remote), timeout=3)
        assert remote.comments == []
    finally:
        remote.allow_post.set()
        await first
    assert len(remote.comments) == remote.closed == 1


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_a_change_before_the_comment_blocks_writes(tmp_path_factory):
    for changed in (
        "item",
        "scope",
        "scope during the reopening read",
        "hold",
        "disabled",
        "different_pr",
        "different_repository",
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _closure_job(tmp_path_factory.mktemp("issue-closure"), monkeypatch) as job:
                await _assert_a_change_before_the_comment_blocks_writes(job, monkeypatch, changed)


async def _assert_a_change_before_the_comment_blocks_writes(job, monkeypatch, changed):
    from app.services import github_issue_closure_service

    sessions, scope_id, item_id = job

    class StateChange(Github):
        async def last_reopened_at(self, owner, repo, number):
            await self.change()
            return await super().last_reopened_at(owner, repo, number)

        async def list_issue_comments(self, owner, repo, number, *, since):
            comments = await super().list_issue_comments(owner, repo, number, since=since)
            if self.state_reason is None:
                await self.change()
            return comments

        async def change(self):
            if changed == "hold":
                monkeypatch.setattr(github_issue_closure_service, "hold_code", lambda: "hold")
            else:
                async with sessions.begin() as db:
                    if changed in {"item", "different_pr"}:
                        item = await db.get(GithubWorkItem, item_id)
                        if changed == "item":
                            item.dispatch_status = "verifying"
                        else:
                            item.pr_number = 6
                    else:
                        scope = await db.get(TeamGithubScope, scope_id)
                        if changed == "disabled":
                            scope.enabled = False
                        elif changed == "different_repository":
                            scope.repo_name = "other"
                        else:
                            scope.merge_policy = "human"

    remote = StateChange()
    if changed == "scope during the reopening read":
        remote.reopen(MERGED_AT - timedelta(days=1))
    await poll(sessions, scope_id, remote)
    assert remote.comments == []
    assert remote.closed == 0


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_existing_comment_does_not_allow_closing_after_claim_changes(tmp_path_factory):
    for changed in ["replacement", "completion"]:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _closure_job(tmp_path_factory.mktemp("issue-closure"), monkeypatch) as job:
                await _assert_existing_comment_does_not_allow_closing_after_claim_changes(job, changed)


async def _assert_existing_comment_does_not_allow_closing_after_claim_changes(job, changed):
    sessions, scope_id, item_id = job
    changed_claim = False

    class ClaimChanged(Github):
        async def list_issue_comments(self, owner, repo, number, *, since):
            nonlocal changed_claim
            comments = await super().list_issue_comments(owner, repo, number, since=since)
            now = datetime.utcnow()
            values = {"next_attempt_at": now + timedelta(hours=1)} if changed == "replacement" else {"completed_at": now}
            async with sessions.begin() as db:
                await db.execute(update(GithubIssueClosure).where(GithubIssueClosure.work_item_id == item_id)
                    .values(**values))
            changed_claim = True
            return comments

    remote = ClaimChanged()
    merge_sha = "a" * 40
    note = f"Delivered in PR #5 at merge commit `{merge_sha}`.\n\n<!-- deck:issue-closure:5:{merge_sha} -->"
    remote.comments = [{"body": note}]

    await poll(sessions, scope_id, remote)

    assert changed_claim
    assert remote.comments == [{"body": note}]
    assert remote.closed == 0


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_invalid_github_merge_evidence_prevents_remote_writes(tmp_path_factory):
    for evidence in (
        {"number": 6},
        {"base": {"repo": {"full_name": "o/other"}}},
        {"state": "open"},
        {"merged": False},
        {"merged_at": None},
        {"merged_at": "not-a-date"},
        {"merged_at": "2026-11-26T07:00:00"},
        {"merge_commit_sha": "not-a-commit"},
    ):
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _closure_job(tmp_path_factory.mktemp("issue-closure"), monkeypatch) as job:
                await _assert_invalid_github_merge_evidence_prevents_remote_writes(job, evidence)


async def _assert_invalid_github_merge_evidence_prevents_remote_writes(job, evidence):
    from app.services.github_issue_closure_service import _deliver

    sessions, scope_id, item_id = job

    class InvalidMerge(Github):
        async def get_pull(self, owner, repo, number):
            return {**(await super().get_pull(owner, repo, number)), **evidence}

    remote = InvalidMerge()
    async with sessions() as db:
        closure = await db.get(GithubIssueClosure, item_id)
        with pytest.raises(GithubClientResponseError, match="GitHub merge"):
            await _deliver(db, scope_id, item_id, closure.next_attempt_at, remote)
        assert closure.completed_at is None
    assert remote.comments == []
    assert remote.closed == 0


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_incomplete_comment_history_cannot_prove_the_note_is_absent(job):
    sessions, scope_id, _ = job
    remote = Github()
    remote.comments = [{"body": "An unrelated comment"}] * 500

    await poll(sessions, scope_id, remote)

    assert len(remote.comments) == 500
    assert remote.closed == 0


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("after_merge", "reason"), [
    pytest.param(timedelta(0), "reopened", id="same second"), pytest.param(timedelta(days=1), "reopened", id="later"),
    *(pytest.param(timedelta(days=1), reason, id=f"reason {name}") for name, reason in UNUSABLE_REASONS.items()),
])
async def test_lost_reply_then_reopened_is_not_closed_again(job, after_merge, reason):
    remote = Github(lose="close")
    assert not await poll_when_due(job, remote)
    assert remote.closed == 1
    remote.lose = None
    remote.reopen(MERGED_AT + after_merge, reason)
    assert await poll_when_due(job, remote)
    assert (remote.issue_state, remote.closed, len(remote.comments)) == ("open", 1, 1)


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("moment", "comments"), [("list_issue_comments", 0), ("create_issue_comment", 1)])
async def test_reopened_between_the_comment_and_the_close(job, monkeypatch, moment, comments):
    # The first moment is just before the comment: then the job writes nothing at all.
    remote = Github()
    request = getattr(remote, moment)

    async def reopened_meanwhile(*args, **kwargs):
        answer = await request(*args, **kwargs)
        remote.reopen(MERGED_AT + timedelta(days=1))
        return answer

    monkeypatch.setattr(remote, moment, reopened_meanwhile)
    assert await poll_when_due(job, remote)
    assert (remote.issue_state, remote.closed, len(remote.comments)) == ("open", 0, comments)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_issue_reopened_before_its_merge_is_closed_once(job):
    remote = Github()
    remote.reopen(MERGED_AT - timedelta(seconds=1))
    assert await poll_when_due(job, remote)
    assert await poll_when_due(job, remote)
    assert (remote.issue_state, remote.closed, len(remote.comments)) == ("closed", 1, 1)


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("unreadable", "reason"), [
    pytest.param(httpx.ReadTimeout("Fixture lost the reopening"), "reopened", id="failed request"),
    pytest.param(GithubClientResponseError("Fixture answer was malformed"), "reopened", id="malformed answer"),
    pytest.param(None, "reopened", id="no event"),
    *(pytest.param(None, reason, id=f"no event, reason {name}") for name, reason in UNUSABLE_REASONS.items()),
])
async def test_unreadable_reopening_waits(job, unreadable, reason):
    remote = Github()
    remote.reopen(unreadable, reason)
    assert not await poll_when_due(job, remote)
    assert (remote.closed, remote.comments) == (0, [])
    remote.reopen(MERGED_AT - timedelta(days=1))
    assert await poll_when_due(job, remote)
    assert (remote.closed, len(remote.comments)) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_retired_job_never_runs_again(job):
    sessions, _, item_id = job
    remote = Github()
    remote.reopen(MERGED_AT + timedelta(days=1))
    # A discussion too long to read does not keep the job waiting: it stops before it reads the comments.
    remote.comments = discussion = [{"body": "An unrelated comment"}] * 500
    assert await poll_when_due(job, remote)
    reads = remote.reads
    async with sessions.begin() as db:
        item = await db.get(GithubWorkItem, item_id)
        await github_verification_service._mark_merged_with_fact(db, item, {"number": 5}, source="closure-test")
    assert await poll_when_due(job, remote)
    assert (remote.reads, remote.closed) == (reads, 0) and remote.comments is discussion and len(discussion) == 500
