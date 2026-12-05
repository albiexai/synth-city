"""Append GitHub check and commit-status evidence from tracked-PR observations."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import cast

import httpx
from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models.database import (
    GithubCheckRunHistory, GithubCheckRunHistoryCoverage, GithubCommitStatusHistory, GithubWorkItem, TeamGithubScope,
)
from app.models.schemas import FactoryDeliveryPolicy
from app.services.github_check_observation import (
    ACTIONS_APP_ID, GithubCheckObservationError, RawCheckObservation, capture_raw_check_observation,
)
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.sqlite_busy_retry import SqliteBusyExhausted, retry_when_busy

logger = logging.getLogger(__name__)
_STATUS_OBSERVATION_TIMEOUT_SECONDS = 5
_STATUS_STATES = ("error", "failure", "pending", "success")
_RECORDER_BUSY_ATTEMPTS = 3


def _insert_once(table: Table, dialect: str):
    insert = postgres_insert if dialect == "postgresql" else sqlite_insert
    return insert(table).on_conflict_do_nothing(index_elements=list(table.primary_key.columns))


async def install_check_history_coverage(conn: AsyncConnection) -> None:
    table = cast(Table, GithubCheckRunHistoryCoverage.__table__)
    await conn.execute(_insert_once(table, conn.dialect.name), {"id": 1, "started_at": datetime.utcnow()})


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _identifier(value: object) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def _completed_rows(
    observation: RawCheckObservation, context: dict, policy: FactoryDeliveryPolicy,
) -> list[dict]:
    required = {(check.name, check.app_slug) for check in policy.required_checks}
    rows = []
    for check in observation.checks:
        if check.get("status") != "completed" or check.get("head_sha") != context["head_sha"]:
            continue
        check_id = _identifier(check.get("id"))
        if check_id is None:
            continue
        app = check.get("app")
        app_id = _identifier(app.get("id")) if isinstance(app, dict) else None
        app_slug = _string(app.get("slug")) if isinstance(app, dict) else None
        name = _string(check.get("name"))
        attempt, job_created_at, workflow_name, path = None, None, None, None
        workflow_run_id = None
        if app_id == ACTIONS_APP_ID and app_slug == "github-actions":
            attempt, created = observation.jobs.get(check_id, (None, None))
            job_created_at = _timestamp(created)
            suite = check.get("check_suite")
            workflow = observation.workflows.get(_identifier(suite.get("id")) or 0) if isinstance(suite, dict) else None
            if workflow is not None:
                workflow_run_id = _identifier(workflow.id)
                workflow_name = _string(workflow.name)
                path = _string(workflow.path)
                if path is not None:
                    path = re.split(r"(?<=\.yml)@|(?<=\.yaml)@", path, maxsplit=1)[0]
            # Let the next existing poll fill missing metadata before the append-only write.
            if not observation.complete and None in (attempt, job_created_at, workflow_name, path):
                continue
        rows.append({
            **context,
            "check_run_id": check_id,
            "check_name": name,
            "app_id": app_id,
            "app_slug": app_slug,
            "required": (name, app_slug) in required,
            "conclusion": _string(check.get("conclusion")),
            "started_at": _timestamp(check.get("started_at")),
            "completed_at": _timestamp(check.get("completed_at")),
            "job_created_at": job_created_at,
            "run_attempt": _identifier(attempt),
            "workflow_run_id": workflow_run_id,
            "workflow_name": workflow_name,
            "workflow_path": path,
        })
    return rows


async def observe_tracked_checks(
    db: AsyncSession, scope: TeamGithubScope, item: GithubWorkItem, client: GithubClient,
    head_sha: str, policy: FactoryDeliveryPolicy,
) -> list[dict]:
    owner, repo = scope.repo_owner, scope.repo_name
    context = {
        "repository": f"{owner}/{repo}".lower(),
        "scope_id": scope.id,
        "pr_number": item.pr_number,
        "policy_revision": item.delivery_policy_revision,
        "head_sha": head_sha,
        "observed_at": datetime.utcnow(),
    }
    try:
        with capture_raw_check_observation() as observation:
            return await client.list_check_runs_for_ref(owner, repo, head_sha)
    except GithubCheckObservationError as exc:
        exc.head_sha = head_sha
        raise
    finally:
        await _persist(db, observation, context, policy)
        await _record_commit_statuses(db, client, owner, repo, context)


async def _record_commit_statuses(
    db: AsyncSession, client: GithubClient, owner: str, repo: str, context: dict,
) -> None:
    pr_number = _identifier(context["pr_number"])
    list_statuses = getattr(client, "list_commit_statuses_for_ref", None)
    if pr_number is None or list_statuses is None or not context["head_sha"] or db.bind is None:
        return

    statuses = []
    contexts: dict[str, str] = {}
    required: dict[str, bool] = {}
    try:
        async with asyncio.timeout(_STATUS_OBSERVATION_TIMEOUT_SECONDS):
            statuses = await list_statuses(owner, repo, context["head_sha"])
            contexts = {
                node_id: name for status in statuses
                if (node_id := _string(status.get("node_id"))) and (name := _string(status.get("context")))
            }
            if contexts:
                required = await client.get_commit_status_requirements(
                    owner, repo, context["head_sha"], pr_number, contexts,
                )
    except (httpx.HTTPError, GithubClientResponseError, TimeoutError) as exc:
        # Keep dated REST evidence even when the requirement lookup is unavailable.
        logger.warning("github_commit_status_observation_failed error_type=%s", type(exc).__name__)

    rows = []
    observed_at = datetime.utcnow()
    for status in statuses:
        status_id = _identifier(status.get("id"))
        name, state = _string(status.get("context")), status.get("state")
        if status_id is None or name is None or state not in _STATUS_STATES:
            continue
        node_id = _string(status.get("node_id"))
        flag = required.get(node_id) if node_id and contexts.get(node_id) == name else None
        rows.append({
            "repository": context["repository"],
            "scope_id": context["scope_id"],
            "pr_number": pr_number,
            "head_sha": context["head_sha"],
            "status_id": status_id,
            "required_state": {True: "required", False: "not_required", None: "unknown"}[flag],
            "context": name,
            "state": state,
            "created_at": _timestamp(status.get("created_at")),
            "updated_at": _timestamp(status.get("updated_at")),
            "observed_at": observed_at,
        })
    await _persist_rows(db, cast(Table, GithubCommitStatusHistory.__table__), rows, "github_commit_status_history")


async def _persist(
    db: AsyncSession, observation: RawCheckObservation, context: dict, policy: FactoryDeliveryPolicy,
) -> None:
    await _persist_rows(
        db, cast(Table, GithubCheckRunHistory.__table__), _completed_rows(observation, context, policy),
        "github_check_history",
    )


async def _persist_rows(db: AsyncSession, table: Table, rows: list[dict], log_prefix: str) -> None:
    bind = db.bind
    if not rows or bind is None:
        return
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    statement = _insert_once(table, engine.dialect.name)
    # Keep recorder transactions independent of verification, including connection-bound callers.
    try:
        async with engine.connect() as history_db:
            async def write():
                await history_db.execute(statement, rows)
                await history_db.commit()

            if engine.dialect.name != "sqlite":
                await write()
                return

            result = await history_db.exec_driver_sql("PRAGMA busy_timeout")
            original_timeout = result.scalar_one()
            # Split the configured lock wait across full transaction attempts. Round up to
            # preserve at least the existing wait window for a lock that outlasts one attempt.
            attempt_timeout = (original_timeout + _RECORDER_BUSY_ATTEMPTS - 1) // _RECORDER_BUSY_ATTEMPTS
            try:
                if attempt_timeout < original_timeout:
                    await history_db.exec_driver_sql(f"PRAGMA busy_timeout={attempt_timeout}")
                # The primary key makes the INSERT and commit safe to replay together.
                await retry_when_busy(history_db, write, route=log_prefix, attempts=_RECORDER_BUSY_ATTEMPTS)
            finally:
                if attempt_timeout < original_timeout and not history_db.invalidated:
                    try:
                        await history_db.exec_driver_sql(f"PRAGMA busy_timeout={original_timeout}")
                    except SQLAlchemyError:
                        await history_db.invalidate()
                        raise
    except (SQLAlchemyError, SqliteBusyExhausted) as exc:
        logger.warning("%s_write_failed error_type=%s", log_prefix, type(exc).__name__)
