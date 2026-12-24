"""Retrospective check history from the real PR verification reader."""
import asyncio
import json
import sqlite3
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models.database import GithubCheckRunHistory
from app.services.github_check_history_service import _persist_rows
from app.services.github_check_observation import GithubCheckObservationError
from app.services.github_client import GithubClient
from app.services.github_verification_service import github_verification_service
from tests.agent_teams.test_github_check_observation import API, SHA, check, job, observe, run
from tests.agent_teams.test_github_verification_service import (
    _database,
    _diagnostic_revision, _item, _owner, _reported_client, _scope,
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
