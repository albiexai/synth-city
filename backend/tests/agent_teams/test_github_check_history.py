"""Retrospective check history from the real PR verification reader."""
import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models.database import (
    GithubAttemptScopeRevision, GithubCheckRunHistory, GithubWorkItem, MailMessage,
)
from app.services import github_accepted_delivery_service, github_verification_service as verification_module
from app.services.agent_mail_service import agent_mail_service
from app.services.github_check_history_service import _persist_rows
from app.services.github_check_observation import GithubCheckObservationError
from app.services.github_client import GithubClient
from app.services.github_verification_service import github_verification_service
from tests.agent_teams.test_github_check_observation import API, SHA, check, job, observe, run
from tests.agent_teams.test_github_verification_service import (
    _database,
    _diagnostic_revision, _implementation_revision, _item, _owner, _reported_client, _scope,
)

CREATED = "2026-11-25T12:00:00Z"
STARTED = "2026-11-25T12:01:00Z"
COMPLETED = "2026-11-25T12:03:00Z"
WORKFLOW = ".github/workflows/feature.yml"
STATUSES_PATH = f"/repos/owner/repo/commits/{SHA}/statuses"


def with_commit_statuses(api, status_api=None):
    def handle(request):
        if request.url.path.endswith("/statuses") or request.url.path in {"/graphql", "/repos/owner/repo"}:
            if status_api is not None:
                return status_api(request)
            assert request.url.path.endswith(f"/commits/{SHA}/statuses")
            return httpx.Response(200, json=[])
        return api(request)

    return httpx.MockTransport(handle)


def commit_status(status_id, state, name="build/external", created=CREATED, updated=COMPLETED):
    return {
        "id": status_id, "node_id": f"status-{status_id}", "context": name, "state": state,
        "created_at": created, "updated_at": updated,
    }


def requirement(status, flag, sha=SHA, repository="Owner/Repo", context=None):
    return {
        "id": status["node_id"],
        "context": status["context"] if context is None else context,
        "isRequired": flag,
        "commit": {"oid": sha, "repository": {"nameWithOwner": repository}},
    }


async def status_history(db):
    rows = await db.execute(text(
        "SELECT * FROM github_commit_status_history ORDER BY status_id, observed_at"
    ))
    return [dict(row) for row in rows.mappings()]


async def history(db):
    table = await db.scalar(text(
        "SELECT name FROM sqlite_master WHERE name = 'github_check_run_history'"
    ))
    assert table == "github_check_run_history", "PR check history is not installed"
    rows = await db.execute(text("SELECT * FROM github_check_run_history"))
    return {row["check_run_id"]: dict(row) for row in rows.mappings()}


async def tracked_client(db, monkeypatch, http, repo="repo", required=("CI", "github-actions")):
    name, app = required
    scope = await _scope(db, repo_owner="owner", repo_name=repo, delivery_policy={
        "required_checks": [{"name": name, "app_slug": app}],
    })
    item = await _item(db, scope, dispatch_status="verifying", pr_number=5)
    pull = _reported_client(scope, item, 5).pull
    pull["head"]["sha"] = SHA
    await db.commit()
    client = GithubClient(http=http, token="polling-token")

    async def get_pull(*args, **kwargs):
        return pull

    monkeypatch.setattr(client, "get_pull", get_pull)
    return scope, item, client


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pr_poll_keeps_each_raw_completed_run_once_with_exact_job_metadata(db, monkeypatch):
    external = check(200, app=23)
    optional = check(201, app=23, name="Optional", status="in_progress", conclusion=None)
    real = [
        check(99, suite=9, conclusion="failure"), check(conclusion="failure"), check(101), external,
    ]
    for row in real:
        row.update(started_at=STARTED, completed_at=COMPLETED)
    api = API(
        [*real, optional],
        [{**run(9), "name": "Former workflow", "path": ".github/workflows/former.yml"},
         {**run(attempt=2), "name": "Feature", "path": WORKFLOW + "@work"}],
        {10: [{**job(101, attempt=2), "created_at": CREATED}]},
        {10: [{**job(conclusion="failure"), "created_at": "2026-11-25T11:59:00Z"}, job(101, attempt=2)]},
        latest=[real[2], external, optional],
    )
    effective = await observe(api)
    assert {row.get("id") for row in effective} == {101, 200, 201, None}
    expected_requests = [str(request.url) for request in api.requests]
    api.requests.clear()
    async with httpx.AsyncClient(transport=with_commit_statuses(api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http)
        await github_verification_service._verify_item(db, scope, item, client)
        assert [str(request.url) for request in api.requests] == expected_requests
        before = await history(db)
        assert set(before) == {99, 100, 101, 200}
        assert {row["repository"] for row in before.values()} == {"owner/repo"}
        assert {row["scope_id"] for row in before.values()} == {scope.id}
        assert {row["head_sha"] for row in before.values()} == {SHA}
        current = before[101]
        assert (current["check_name"], current["app_slug"], current["conclusion"], current["required"]) == (
            "CI", "github-actions", "success", 1,
        )
        assert datetime.fromisoformat(current["started_at"]) == datetime(2026, 11, 25, 12, 1)
        assert datetime.fromisoformat(current["completed_at"]) == datetime(2026, 11, 25, 12, 3)
        assert datetime.fromisoformat(current["job_created_at"]) == datetime(2026, 11, 25, 12)
        assert (current["run_attempt"], current["workflow_name"], current["workflow_path"]) == (2, "Feature", WORKFLOW)
        assert before[100]["conclusion"] == "failure"
        assert before[100]["run_attempt"] == 1
        assert [before[check]["workflow_run_id"] for check in (99, 100, 101)] == [9, 10, 10]
        assert datetime.fromisoformat(before[100]["job_created_at"]) == datetime(2026, 11, 25, 11, 59)
        assert before[99]["job_created_at"] is None and before[99]["run_attempt"] is None
        assert before[99]["workflow_name"] == "Former workflow"
        assert before[200]["app_slug"] == "external" and before[200]["required"] == 0
        for field in ("job_created_at", "run_attempt", "workflow_run_id", "workflow_name", "workflow_path"):
            assert before[200][field] is None

        optional.update(status="completed", conclusion="success", completed_at=COMPLETED)
        external["completed_at"] = "2026-11-25T12:04:00Z"
        await github_verification_service._verify_item(db, scope, item, client)
        after = await history(db)
        assert set(after) == {99, 100, 101, 200, 201}
        assert {key: after[key] for key in before} == before
        assert after[201]["required"] == 0
        assert item.last_verified_sha == SHA
        assert item.status_note == "PR #5 is draft. The owner must mark it ready."


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_external_required_check_is_classified_per_repository(db, monkeypatch):
    api = API([check(100, app=23, name="Build elsewhere")])
    async with httpx.AsyncClient(transport=with_commit_statuses(api), base_url="https://api.github.com") as http:
        for repo, required in (("RepoA", "Build elsewhere"), ("RepoB", "Another check")):
            scope, item, client = await tracked_client(db, monkeypatch, http, repo, (required, "external"))
            await github_verification_service._verify_item(db, scope, item, client)
    rows = await db.execute(text(
        "SELECT repository, check_run_id, required FROM github_check_run_history ORDER BY repository"
    ))
    assert rows.all() == [("owner/repoa", 100, 1), ("owner/repob", 100, 0)]


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_head", [False, True])
async def test_partial_read_defers_actions_until_metadata_can_be_recorded(db, monkeypatch, foreign_head):
    rows = [check(), check(200, app=23)]
    if foreign_head:
        rows.append({**check(300, app=23), "head_sha": "b" * 40})
    api = API(rows, [{**run(), "name": "Feature", "path": WORKFLOW}], jobs={10: []})
    async with httpx.AsyncClient(transport=with_commit_statuses(api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http)
        reason = "check_head_mismatch" if foreign_head else "incomplete_current_jobs"
        with pytest.raises(GithubCheckObservationError, match=reason):
            await github_verification_service._verify_item(db, scope, item, client)
        await db.rollback()
        assert set(await history(db)) == {200}
        await db.refresh(scope)
        await db.refresh(item)
        api.checks = rows[:2]
        api.jobs = {10: [{**job(), "created_at": CREATED}]}
        await github_verification_service._verify_item(db, scope, item, client)
    completed = await history(db)
    assert set(completed) == {100, 200}
    row = completed[100]
    assert datetime.fromisoformat(row["job_created_at"]) == datetime(2026, 11, 25, 12)
    assert (row["run_attempt"], row["workflow_name"], row["workflow_path"]) == (1, "Feature", WORKFLOW)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_existing_poll_paths_record_history():
    stage_rows = ('diagnostic', 'human_review', 'merge_wait', 'stall_fallback')
    for stage in stage_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                async with _database() as db:
                    await _check_existing_poll_paths_record_history(db, monkeypatch, stage)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {stage=}")
            raise


async def _check_existing_poll_paths_record_history(db, monkeypatch, stage):
    api = API([check(200, app=23)])
    verification = github_verification_service
    async with httpx.AsyncClient(transport=with_commit_statuses(api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http, required=("CI", "external"))
        monkeypatch.setattr(client, "get_combined_status_for_ref", AsyncMock(return_value={"state": "success"}))
        if stage == "diagnostic":
            slot, member = await _owner(db, scope)
            item.dispatch_status, item.attempt_phase = "dispatched", "diagnostic"
            item.dispatch_nonce, item.owner_slot_id, item.active_scope_revision = "diagnostic", slot.id, 1
            revision, _ = await _diagnostic_revision(db, scope, item, slot, member)
            await verification._observe_diagnostic_checks(db, scope, item, revision, client)
        elif stage == "human_review":
            item.last_verified_sha = SHA
            await verification._process_review_item(db, scope, item, client)
        elif stage == "merge_wait":
            assert not await verification._wait_for_merge_checks(db, scope, item, client, SHA)
        else:
            item.merge_wait_head_sha = SHA
            item.status_note = "Auto-merge blocked: GitHub checks stalled for 60 minutes on head."
            pull = await client.get_pull("owner", "repo", 5)
            assert await verification._cleared_fallback_note(db, scope, item, client, pull)
    assert set(await history(db)) == {200}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_history_write_failure_does_not_change_verification(db, monkeypatch, caplog):
    api = API([check()], [run()], jobs={10: [job()]})
    await db.execute(text("DROP TABLE IF EXISTS github_check_run_history"))
    async with httpx.AsyncClient(transport=with_commit_statuses(api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http)
        await github_verification_service._verify_item(db, scope, item, client)
    assert "github_check_history_write_failed" in caplog.text
    assert item.last_verified_sha == SHA


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("recovers", [True, False], ids=["recovers", "exhausts"])
async def test_history_busy_replays_in_isolation_and_counts_attempts(tmp_path, caplog, recovers):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'check-history.db'}")
    table = GithubCheckRunHistory.__table__
    configured_timeout = 3000

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection, _record):
        database.configure_sqlite_connection(connection, busy_timeout_ms=configured_timeout)

    attempts = []
    first_attempt = asyncio.Event()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def busy(_connection, cursor, statement, _parameters, _context, _many):
        if not statement.startswith("INSERT INTO github_check_run_history"):
            return
        cursor.execute("PRAGMA busy_timeout")
        attempts.append(cursor.fetchone()[0])
        first_attempt.set()
        if not recovers:
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError(statement, None, error)

    try:
        async with engine.begin() as connection:
            await connection.run_sync(table.create)
        async with async_sessionmaker(engine)() as caller, engine.connect() as locker:
            caller_connection = await caller.connection()
            transaction = caller.sync_session.get_transaction()
            row = dict(repository="owner/repo", check_run_id=11, head_sha=SHA, scope_id=1,
                       required=True, observed_at=datetime.utcnow())
            if recovers:
                await locker.exec_driver_sql("BEGIN IMMEDIATE")

                async def release_lock():
                    await asyncio.wait_for(first_attempt.wait(), timeout=5)
                    # This spans the first attempt and the previous total retry window of 0.9 seconds.
                    await asyncio.sleep(1.2)
                    await locker.rollback()

                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(release_lock())
                    await _persist_rows(caller, table, [row, row], "github_check_history")
            else:
                await _persist_rows(caller, table, [row, row], "github_check_history")

            assert (await caller.connection()) is caller_connection
            assert caller.sync_session.get_transaction() is transaction
            assert set(await history(caller)) == ({11} if recovers else set())
            busy_attempts = 1 if recovers else 3
            assert len(attempts) == (2 if recovers else 3)
            assert attempts[0] * 3 >= configured_timeout
            messages = [record.getMessage() for record in caplog.records]
            assert sum(message.startswith("sqlite_busy route=github_check_history ") for message in messages) == busy_attempts
            assert sum(message.startswith("github_check_history_write_failed ") for message in messages) == int(not recovers)
            # The caller and locker still hold their connections, so borrow the recorder's again.
            async with engine.connect() as restored:
                assert (await restored.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == configured_timeout
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_installation_sets_check_history_coverage_before_any_poll(db, monkeypatch):
    monkeypatch.setattr(database, "engine", db.bind)
    await db.execute(text("DROP TABLE github_commit_status_history"))
    await db.commit()
    await database.init_db()
    assert await status_history(db) == []
    coverage_table = "github_check_run_history_coverage"
    assert await db.scalar(text("SELECT name FROM sqlite_master WHERE name = :name"), {"name": coverage_table})
    started = await db.scalar(text("SELECT started_at FROM github_check_run_history_coverage"))
    assert started is not None
    await db.commit()
    await database.init_db()
    assert (await db.scalars(text("SELECT started_at FROM github_check_run_history_coverage"))).all() == [started]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_commit_status_replay_keeps_paginated_dated_events_and_check_runs(db, monkeypatch):
    pending = commit_status(501, "pending", updated=CREATED)
    success = commit_status(502, "success", created="2026-11-25T14:03:00+02:00")
    optional = commit_status(503, "failure", name="deploy/optional")
    numeric_page = f"/repositories/123/commits/{SHA}/statuses"
    requests = []

    def status_api(request):
        assert request.headers["Authorization"] == "Bearer polling-token"
        requests.append(request.url.path)
        if request.url.path == STATUSES_PATH:
            assert request.method == "GET" and request.url.params == httpx.QueryParams(per_page=100)
            return httpx.Response(200, json=[success, optional], headers={
                "Link": f'<https://api.github.com{numeric_page}?per_page=100&page=2>; rel="next"',
            })
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(200, json={"id": 123, "full_name": "owner/repo"})
        if request.url.path == numeric_page:
            assert request.method == "GET" and request.url.params["page"] == "2"
            return httpx.Response(200, json=[pending])
        assert request.url.path == "/graphql" and request.method == "POST"
        query = json.loads(request.content)
        assert "isRequired(pullRequestNumber: $pr)" in query["query"]
        assert query["variables"] == {"ids": ["status-502", "status-503", "status-501"], "pr": 5}
        return httpx.Response(200, json={"data": {"nodes": [
            requirement(pending, True), requirement(success, True), requirement(optional, False),
        ]}})

    api = API([check(200, app=23)])
    async with httpx.AsyncClient(transport=with_commit_statuses(api, status_api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http, required=("CI", "external"))
        await github_verification_service._verify_item(db, scope, item, client)
        rows = await status_history(db)
        assert requests == [STATUSES_PATH, "/repos/owner/repo", numeric_page, "/graphql"]
        assert [(row["status_id"], row["context"], row["state"], row["required_state"]) for row in rows] == [
            (501, "build/external", "pending", "required"),
            (502, "build/external", "success", "required"),
            (503, "deploy/optional", "failure", "not_required"),
        ]
        assert datetime.fromisoformat(rows[0]["created_at"]) == datetime(2026, 11, 25, 12)
        assert datetime.fromisoformat(rows[0]["updated_at"]) == datetime(2026, 11, 25, 12)
        assert datetime.fromisoformat(rows[1]["created_at"]) == datetime(2026, 11, 25, 12, 3)
        assert datetime.fromisoformat(rows[1]["updated_at"]) == datetime(2026, 11, 25, 12, 3)
        assert {(row["repository"], row["scope_id"], row["pr_number"], row["head_sha"]) for row in rows} == {
            ("owner/repo", scope.id, 5, SHA),
        }
        await github_verification_service._verify_item(db, scope, item, client)
        assert await status_history(db) == rows
    assert set(await history(db)) == {200}
    assert item.last_verified_sha == SHA
    assert item.status_note == "PR #5 is draft. The owner must mark it ready."


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_commit_status_requirement_needs_exact_native_evidence(db, monkeypatch):
    status = commit_status(501, "success")
    statuses = [status]
    classification = None

    def status_api(request):
        if request.url.path == STATUSES_PATH:
            return httpx.Response(200, json=statuses)
        assert request.url.path == "/graphql"
        if classification is None:
            return httpx.Response(403)
        return httpx.Response(200, json={"data": {"nodes": [classification]}})

    api = API([check(200, app=23)])
    async with httpx.AsyncClient(transport=with_commit_statuses(api, status_api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http, required=("CI", "external"))
        await github_verification_service._verify_item(db, scope, item, client)
        original = await status_history(db)
        assert [row["required_state"] for row in original] == ["unknown"]
        mismatches = {
            "commit SHA": requirement(status, True, sha="b" * 40),
            "repository": requirement(status, True, repository="Other/Repo"),
            "context name": requirement(status, True, context="other/build"),
        }
        for binding, classification in mismatches.items():
            await github_verification_service._verify_item(db, scope, item, client)
            assert await status_history(db) == original, binding

        # The valid REST row is last so the GraphQL lookup uses its context for the shared node ID.
        statuses.insert(0, {**status, "id": 502, "context": "other/build"})
        classification = requirement(status, True)
        await github_verification_service._verify_item(db, scope, item, client)
    later = await status_history(db)
    assert later[:1] == original
    assert [(row["status_id"], row["required_state"]) for row in later] == [
        (501, "unknown"), (501, "required"), (502, "unknown"),
    ]
    assert item.last_verified_sha == SHA


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_status_observation_keeps_its_rest_rows_when_graphql_is_limited(db, monkeypatch):
    requests = []

    def status_api(request):
        requests.append(request.url.path)
        if request.url.path == STATUSES_PATH:
            return httpx.Response(200, json=[commit_status(500 + len(requests), "success")])
        return httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]})

    api = API([check(200, app=23)])
    async with httpx.AsyncClient(transport=with_commit_statuses(api, status_api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http, required=("CI", "external"))
        for _ in range(2):
            await github_verification_service._verify_item(db, scope, item, client)
    # The second poll still reads REST and sends no GraphQL request.
    assert requests == [STATUSES_PATH, "/graphql", STATUSES_PATH]
    assert [(row["status_id"], row["required_state"]) for row in await status_history(db)] == [
        (501, "unknown"), (503, "unknown"),
    ]
    assert item.last_verified_sha == SHA


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_commit_status_pagination_cannot_switch_heads(db, monkeypatch):
    def status_api(request):
        assert request.url.path == STATUSES_PATH
        return httpx.Response(200, json=[commit_status(501, "pending")], headers={
            "Link": f'<https://api.github.com/repos/owner/repo/commits/{"b" * 40}/statuses?per_page=100&page=2>; rel="next"',
        })

    api = API([check(200, app=23)])
    async with httpx.AsyncClient(transport=with_commit_statuses(api, status_api), base_url="https://api.github.com") as http:
        scope, item, client = await tracked_client(db, monkeypatch, http, required=("CI", "external"))
        await github_verification_service._verify_item(db, scope, item, client)
    assert await status_history(db) == []
    assert set(await history(db)) == {200}
    assert item.last_verified_sha == SHA


# --- #3266: no write stays open while a poll reads checks or asks GitHub -----------------------------------------


class PollFile:
    """A database file with the factory's session settings, and a second connection that tries to write."""

    def __init__(self, path, maker):
        self.path, self.maker, self.reads, self.blocked = path, maker, [], []

    def write_is_open(self):
        other = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            return False
        except sqlite3.OperationalError:
            return True
        finally:
            other.close()

    def note(self, name):
        self.reads.append(name)
        if self.write_is_open():
            self.blocked.append(name)

    def watch(self, monkeypatch, client):
        """Note each check read and each GitHub request that starts while a write is open."""
        def noted(name, real):
            async def call(*args, **kwargs):
                self.note(name)
                return await real(*args, **kwargs)
            return call

        for name in ("get_pull", "get_repository", "get_issue", "list_check_runs_for_ref",
                     "get_combined_status_for_ref", "merge_pull"):
            if hasattr(client, name):
                monkeypatch.setattr(client, name, noted(name, getattr(client, name)))
        for module in (verification_module, github_accepted_delivery_service):
            monkeypatch.setattr(module, "observe_tracked_checks", noted("observe", module.observe_tracked_checks))


@asynccontextmanager
async def poll_file(tmp_path):
    path = tmp_path / "poll.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    event.listen(engine.sync_engine, "connect",
                 lambda connection, _: database.configure_sqlite_connection(connection, busy_timeout_ms=300))
    async with engine.begin() as connection:
        await connection.run_sync(database.Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with maker() as db:
            yield db, PollFile(path, maker)
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ordinary", "scope_revision", "diagnostic", "diagnostic_without_owner"])
async def test_a_known_failed_head_leaves_no_write_open_for_the_next_item(tmp_path, monkeypatch, caplog, kind):
    heads = {5: "a" * 40, 6: "b" * 40}
    poll = 0

    def github(request):
        if request.url.path.endswith("/actions/runs"):
            return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})
        if not request.url.path.endswith("/check-runs"):
            return httpx.Response(200, json=[])
        head = request.url.path.split("/commits/")[1].split("/")[0]
        number = next(number for number, sha in heads.items() if sha == head)
        # Each poll sees a rerun that failed again on the same head.
        row = {**check(100 * poll + number, app=23, conclusion="failure"), "head_sha": head}
        return httpx.Response(200, json={"total_count": 1, "check_runs": [row]})

    async with poll_file(tmp_path) as (db, file), httpx.AsyncClient(
            transport=httpx.MockTransport(github), base_url="https://api.github.com") as http:
        scope = await _scope(db, repo_owner="owner", repo_name="repo", max_continuation_failed_heads=9, delivery_policy={
            "required_checks": [{"name": "CI", "app_slug": "external"}]})
        slot, member = await _owner(db, scope)
        pulls = {}
        for number, head in heads.items():
            item = await _item(
                db, scope, issue_number=number, pr_number=number, dispatch_status="verifying", owner_slot_id=slot.id,
                dispatch_nonce=f"attempt-{number}", dispatch_head_ref=f"deck/slot-1/issue-{number}/attempt")
            pulls[number] = _reported_client(scope, item, number).pull
            pulls[number]["head"]["sha"] = head
            if kind != "ordinary":
                item.active_scope_revision = 1
                if kind == "scope_revision":
                    await _implementation_revision(db, scope, item, slot, member, max_failed_heads=9)
                else:
                    item.dispatch_status, item.attempt_phase = "dispatched", "diagnostic"
                    await _diagnostic_revision(db, scope, item, slot, member, max_failed_heads=9)
        if kind == "diagnostic_without_owner":
            member.team_slot_id = None
        await db.commit()
        client = GithubClient(http=http, token="polling-token")
        monkeypatch.setattr(client, "get_pull", AsyncMock(side_effect=lambda _owner, _repo, number: pulls[number]))
        file.watch(monkeypatch, client)

        for poll in (1, 2, 3):
            if kind == "scope_revision":  # The owner submits the same head again.
                for item in (await db.scalars(select(GithubWorkItem))).all():
                    item.dispatch_status = "verifying"
                    revision = await db.scalar(select(GithubAttemptScopeRevision).where(
                        GithubAttemptScopeRevision.work_item_id == item.id))
                    revision.status, revision.submitted_head_sha = "submitted", heads[item.pr_number]
                await db.commit()
            await github_verification_service.process_scope(db, scope, client)
            assert not file.write_is_open(), f"poll {poll} ended with an open write"
            notes = (await db.scalars(select(GithubWorkItem.status_note))).all()
            assert len(notes) == 2 and all("fail" in note for note in notes)

        assert file.reads.count("observe") == 6 and file.blocked == []
        assert set(await history(db)) == {105, 106, 205, 206, 305, 306}
        assert "sqlite_busy" not in caplog.text
        if kind in ("scope_revision", "diagnostic"):  # The repeated notice is still one message for each item.
            assert len((await db.scalars(select(MailMessage))).all()) == 2


async def _poll_case(db, monkeypatch, tmp_path, path):
    """One item that takes the named path, its client, and the step that runs the path."""
    from tests.agent_teams.test_merged_item_settlement import _accepted
    from tests.agent_teams.test_merge_attempts import _enable_ordinary_merge, _ordinary
    from tests.agent_teams.test_settled_revision_promotion import settled_case

    verification = github_verification_service
    if path == "accepted_delivery":
        _, client, deliver = await _accepted(db, monkeypatch, tmp_path)
        return client, deliver
    if path == "merge_wait":
        _enable_ordinary_merge(monkeypatch)
        scope, _, client = await _ordinary(db)
    elif path.startswith("settled"):
        monkeypatch.setattr(database.settings, "mail_capability_tokens_required", True)
        case = await settled_case(db, draft=path == "settled_draft")
        scope, client = case.scope, case.client
        if path == "settled_draft":  # The second poll finds its note unchanged and has nothing to write.
            await verification.process_scope(db, scope, client)
    else:
        green = [{**check(200, app=23), "head_sha": "sha"}]
        policy = {} if path == "commit_status" else {"required_checks": [{"name": "CI", "app_slug": "external"}]}
        scope = await _scope(db, base_ref="origin/HEAD", delivery_policy=policy,
                             merge_policy="auto" if path == "stall_fallback" else "human")
        item = await _item(db, scope, pr_number=5, dispatch_base_ref="origin/HEAD", dispatch_status="verifying")
        client = _reported_client(scope, item, 5)
        client.pull["draft"] = False
        client.check_runs = [] if path == "commit_status" else green
        client.combined_status = {"state": "success", "statuses": [{"context": "ci", "state": "success"}], "total_count": 1}
        client.get_repository = AsyncMock(return_value={"default_branch": "master"})
        if path in ("human_review", "stall_fallback"):
            item.dispatch_status, item.last_verified_sha = "ready_for_review", "sha"
        if path == "stall_fallback":
            item.dispatch_status, item.merge_wait_head_sha = "awaiting_human_review", "sha"
            item.status_note = "Auto-merge blocked: GitHub checks stalled for 60 minutes on head sha."
        await db.commit()
    return client, lambda: verification.process_scope(db, scope, client)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "verify", "commit_status", "human_review", "merge_wait", "stall_fallback", "accepted_delivery", "settled_promotion",
    "settled_draft",
])
async def test_no_write_is_open_when_a_poll_path_asks_github(tmp_path, monkeypatch, path):
    async with poll_file(tmp_path) as (db, file):
        client, run_path = await _poll_case(db, monkeypatch, tmp_path, path)
        assert not file.write_is_open()
        file.watch(monkeypatch, client)
        await run_path()
        assert "get_pull" in file.reads and ("observe" in file.reads or path == "settled_draft")
        # The merge call of an accepted delivery keeps its write on purpose: its authority holds until GitHub answers.
        assert file.blocked == (["merge_pull"] if path == "accepted_delivery" else [])
        assert not file.write_is_open()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("request_name", ["get_pull", "get_combined_status_for_ref"])
@pytest.mark.parametrize("decision", [
    "cancelled", "other_pull_request", "other_policy", "withdrawn_revision", "other_submitted_head",
    "same_head_again", "other_verification_head",
])
async def test_a_decision_made_while_github_answers_a_promotion_stays(tmp_path, monkeypatch, request_name, decision):
    async with poll_file(tmp_path) as (db, file):
        policy = {} if request_name != "get_pull" else {"required_checks": [{"name": "CI", "app_slug": "external"}]}
        scope = await _scope(db, delivery_policy=policy)
        slot, member = await _owner(db, scope)
        item = await _item(db, scope, pr_number=5, dispatch_status="verifying", owner_slot_id=slot.id,
                           dispatch_nonce="attempt-1", active_scope_revision=1)
        revision, _ = await _implementation_revision(db, scope, item, slot, member)
        item_id = item.id  # A refused promotion rolls back and expires the loaded rows.
        client = _reported_client(scope, item, 5)
        client.pull["draft"] = False
        client.check_runs = [] if policy == {} else [{**check(200, app=23), "head_sha": "sha"}]
        client.combined_status = {"state": "success", "statuses": [{"context": "ci", "state": "success"}], "total_count": 1}
        change = {
            "cancelled": (GithubWorkItem, item.id, {"dispatch_status": "cancelled", "status_note": "Stopped."}),
            "other_pull_request": (GithubWorkItem, item.id, {"pr_number": 9, "status_note": "Reported again."}),
            "other_policy": (GithubWorkItem, item.id, {"delivery_policy_revision": 7}),
            "withdrawn_revision": (GithubAttemptScopeRevision, revision.id, {"status": "cancelled"}),
            "other_submitted_head": (GithubAttemptScopeRevision, revision.id, {"submitted_head_sha": "newer"}),
            "same_head_again": (GithubAttemptScopeRevision, revision.id, {"submitted_at": datetime(2030, 1, 1)}),
            "other_verification_head": (GithubWorkItem, item.id, {"verification_head_sha": "newer"}),
        }[decision]
        real, calls = getattr(client, request_name), 0
        # The first pull request read comes before the checks. The later one belongs to the promotion.
        decided_at = 2 if request_name == "get_pull" else 1

        async def answer(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == decided_at:
                async with file.maker() as other:
                    model, key, values = change
                    row = await other.get(model, key)
                    for name, value in values.items():
                        setattr(row, name, value)
                    await other.commit()
            return await real(*args, **kwargs)

        monkeypatch.setattr(client, request_name, answer)
        await github_verification_service.process_scope(db, scope, client)

        assert calls >= decided_at
        async with file.maker() as fresh:
            model, key, values = change
            row = await fresh.get(model, key)
            assert {name: getattr(row, name) for name in values} == values
            saved = await fresh.get(GithubWorkItem, item_id)
            assert saved.dispatch_status == values.get("dispatch_status", "verifying")
            assert saved.last_verified_sha is None
        assert not file.write_is_open()


# A late answer: the request that brings it, which call of that request, and whether it charges a failure.
_LATE_ANSWERS = {
    "status_failed": ("get_combined_status_for_ref", 1, True), "status_pending": ("get_combined_status_for_ref", 1, False),
    "status_empty": ("get_combined_status_for_ref", 1, False), "status_never": ("get_combined_status_for_ref", 1, True),
    "status_timeout": ("get_combined_status_for_ref", 1, False), "checks_failed": ("list_check_runs_for_ref", 1, True),
    "checks_pending": ("list_check_runs_for_ref", 1, False), "checks_unreadable": ("list_check_runs_for_ref", 1, False),
    "first_pull_other_base": ("get_pull", 1, True), "first_pull_other_head": ("get_pull", 1, False),
    "first_pull_closed": ("get_pull", 1, False), "pull_other_base": ("get_pull", 2, True),
    "pull_timeout": ("get_pull", 2, False),
}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("newer", ["submitted_head", "attempt", None])
@pytest.mark.parametrize("answer", _LATE_ANSWERS)
async def test_a_late_answer_changes_nothing_that_is_newer_than_its_request(tmp_path, monkeypatch, answer, newer):
    request_name, late_call, charges = _LATE_ANSWERS[answer]
    async with poll_file(tmp_path) as (db, file):
        scope = await _scope(db)
        slot, member = await _owner(db, scope)
        item = await _item(db, scope, pr_number=5, dispatch_status="verifying", owner_slot_id=slot.id,
                           dispatch_nonce="attempt-1", active_scope_revision=1, verification_head_sha="sha",
                           verification_started_at=datetime.utcnow(), status_note="Verifying.")
        revision, _ = await _implementation_revision(db, scope, item, slot, member)
        revision.submitted_at = datetime.utcnow() - timedelta(days=answer == "status_never")
        await db.commit()
        item_id, revision_id = item.id, revision.id
        client = _reported_client(scope, item, 5)
        client.pull["draft"] = False
        client.combined_status = {"state": "success", "statuses": [{"context": "ci", "state": "success"}], "total_count": 1}
        file.watch(monkeypatch, client)
        real, calls = getattr(client, request_name), 0

        async def stored():
            async with file.maker() as fresh:
                return [{column.name: getattr(row, column.name) for column in row.__table__.columns}
                        for row in (await fresh.get(GithubWorkItem, item_id),
                                    await fresh.get(GithubAttemptScopeRevision, revision_id))]

        before = None

        async def late(*args, **kwargs):
            nonlocal before, calls
            calls += 1
            value = await real(*args, **kwargs)
            if calls != late_call:
                return value
            async with file.maker() as other:
                row, submitted = await other.get(GithubWorkItem, item_id), await other.get(GithubAttemptScopeRevision, revision_id)
                if newer == "submitted_head":
                    submitted.submitted_head_sha, submitted.submitted_at = "newer", datetime.utcnow()
                    row.status_note = "The newer head is submitted."
                elif newer == "attempt":
                    row.dispatch_nonce, row.dispatch_status = "attempt-2", "dispatched"
                    row.status_note = "The new attempt is healthy."
                await other.commit()
            before = await stored()
            if answer.endswith("timeout"):
                raise httpx.ReadTimeout("GitHub did not answer in time")
            if answer == "checks_unreadable":
                raise GithubCheckObservationError("The checks could not be read.")
            if answer.startswith("checks"):
                return [{**check(200, app=23, conclusion="failure" if charges else None), "head_sha": "sha"}]
            if answer == "status_failed" or answer == "status_pending":
                return {"state": "failure" if charges else "pending", "statuses": [{"context": "ci"}]}
            if answer.startswith("status"):
                return {"state": "pending", "statuses": []}
            changed = {"base": {**value["base"], "ref": "another"}} if answer.endswith("base") else (
                {"head": {**value["head"], "sha": "newer"}} if answer.endswith("head") else {"state": "closed"})
            return {**value, **changed}

        monkeypatch.setattr(client, request_name, late)
        await github_verification_service.process_scope(db, scope, client)

        assert calls >= late_call and file.blocked == [] and not file.write_is_open()
        after = await stored()
        if newer is not None:
            assert after == before
        else:  # The same answer about the current head still counts, or says why the item waits.
            assert after[0]["status_note"] != before[0]["status_note"]
            assert after[1]["failed_head_count"] == int(charges)


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [True, False])
async def test_a_repeated_delivery_commits_only_on_request_and_wakes_nobody(tmp_path, monkeypatch, commit):
    async with poll_file(tmp_path) as (db, file):
        scope = await _scope(db)
        _, member = await _owner(db, scope)
        await db.commit()
        wake = AsyncMock(return_value=[])
        monkeypatch.setattr(agent_mail_service, "auto_nudge_members", wake)
        mail = verification_module.MailMessageCreate(recipient_member_id=member.id, subject="Checks", body_markdown="Failed")
        first = await agent_mail_service.send_message(db, mail, delivery_key="one")
        assert wake.await_count == 1

        scope.repo_path = "/changed/by/the/caller"
        again = await agent_mail_service.send_message(db, mail, delivery_key="one", commit=commit)

        assert again.id == first.id and wake.await_count == 1
        assert file.write_is_open() is not commit
        async with file.maker() as other:
            saved = await other.get(type(scope), scope.id)
            assert (saved.repo_path == "/changed/by/the/caller") is commit
