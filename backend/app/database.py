"""Database setup with SQLAlchemy async."""
import hashlib
import json
import logging
import re
from uuid import uuid4

from sqlalchemy import Column, DateTime, Integer, Table, event, select, text, update
from sqlalchemy.exc import OperationalError
from fastapi import Request
from starlette.requests import HTTPConnection
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from app.models.base import Base, configure_sqlite_connection, stop_broken_connections_at_once

from app.config import settings
from app.upgrade_bootstrap import prepare_resource_locations

logger = logging.getLogger(__name__)


SLOT_CHANGE_COVERAGE = Table(
    "slot_change_coverage", Base.metadata,
    Column("id", Integer, primary_key=True),
    Column("started_at", DateTime, nullable=False),
)


# Settle the default file set before any engine can open or create a database.
settings.database_url, settings.bridge_attachment_dir = prepare_resource_locations(
    settings.database_url,
    settings.bridge_attachment_dir,
    database_explicit="database_url" in settings.model_fields_set,
    attachment_explicit="bridge_attachment_dir" in settings.model_fields_set,
    test_instance=settings.test_instance,
)

# hide_parameters covers SQLAlchemy only. At DEBUG the driver logs each call with its values, so also chat text.
logging.getLogger("aiosqlite").setLevel(logging.WARNING)

# Create async engine
engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    future=True,
    hide_parameters=True,
)


if settings.database_url.startswith("sqlite"):
    stop_broken_connections_at_once(engine.sync_engine)
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _):
        configure_sqlite_connection(dbapi_conn)

# Create async session factory
AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# The sessions that get_db opened for a request, on the request's scope.
REQUEST_SESSIONS = "synth_city_request_sessions"
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def commit_before_answer(connection: HTTPConnection):
    """Save a write before its answer is sent (#2971). Declare it with ``scope="function"``.

    get_db commits only after FastAPI has sent the answer. This dependency ends earlier: after the handler returns and
    before the answer. A handler that raises commits nothing here. It takes the session that get_db already opened for
    the request and never opens one, so a route without a session still has none.
    """
    yield
    if connection.scope["type"] != "http" or connection.scope["method"] in _READ_METHODS:
        return
    for session in connection.scope.get(REQUEST_SESSIONS, ()):
        # After a commit of the route itself nothing is pending, and a second one would run the commit listeners.
        if session.in_transaction():
            await session.commit()


async def get_db(request: Request = None) -> AsyncSession:
    """Dependency for getting async database sessions.

    FastAPI injects the request; a direct caller may pass none. It names the route in the log, and it carries the
    session to commit_before_answer.
    """
    async with AsyncSessionLocal() as session:
        if request is not None:
            request.scope.setdefault(REQUEST_SESSIONS, []).append(session)
        try:
            yield session
            await session.commit()
        except OperationalError as exc:
            # Do not format the exception: SQLAlchemy includes the SQL and,
            # without hide_parameters, potentially secret bound parameters.
            statement_operation = (exc.statement or "").lstrip().split(None, 1)
            operation = statement_operation[0].upper() if statement_operation else "UNKNOWN"
            if operation not in {
                "SELECT", "INSERT", "UPDATE", "DELETE", "BEGIN", "COMMIT",
                "ROLLBACK", "SAVEPOINT", "RELEASE", "PRAGMA", "ALTER",
                "CREATE", "DROP",
            }:
                operation = "OTHER"
            route = getattr(getattr(request, "scope", {}).get("route"), "path", None) if request is not None else None
            logger.warning(
                "database_operation_failed dialect=%s sqlite_code=%s "
                "sqlite_name=%s operation=%s route=%s",
                engine.dialect.name,
                getattr(exc.orig, "sqlite_errorcode", None),
                getattr(exc.orig, "sqlite_errorname", None),
                operation,
                route or (request.url.path if request is not None else "unknown"),
            )
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


def _sqlite_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _sqlite_columns(conn, table_name: str) -> set[str]:
    result = await conn.execute(text(f"PRAGMA table_info({_sqlite_ident(table_name)})"))
    return {row[1] for row in result.fetchall()}


async def _sqlite_create_approval_tables(conn) -> None:
    from app.models.database import GithubApprovalRequest, GithubAttemptScopeRevision, GithubRevisionReview

    def create_tables(sync_conn) -> None:
        GithubApprovalRequest.__table__.create(sync_conn, checkfirst=True)
        GithubAttemptScopeRevision.__table__.create(sync_conn, checkfirst=True)
        GithubRevisionReview.__table__.create(sync_conn, checkfirst=True)
        for table in (
            GithubApprovalRequest.__table__,
            GithubAttemptScopeRevision.__table__,
            GithubRevisionReview.__table__,
        ):
            for index in table.indexes:
                index.create(sync_conn, checkfirst=True)

    await conn.run_sync(create_tables)


async def _sqlite_ensure_unique_partial_index(
    conn,
    *,
    table_name: str,
    index_name: str,
    columns: tuple[str, ...],
    predicate: str,
    duplicate_preflight: str,
) -> None:
    index_rows = (
        await conn.execute(text(f"PRAGMA index_list({_sqlite_ident(table_name)})"))
    ).all()
    index_row = next((row for row in index_rows if row[1] == index_name), None)
    index_columns: tuple[str, ...] = ()
    index_sql = None
    if index_row is not None:
        index_columns = tuple(
            row[2]
            for row in (
                await conn.execute(
                    text(f"PRAGMA index_info({_sqlite_ident(index_name)})")
                )
            ).all()
        )
        index_sql = (
            await conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'index' AND name = :index_name"
                ),
                {"index_name": index_name},
            )
        ).scalar_one_or_none()
    normalized_sql = "".join(str(index_sql or "").lower().split())
    normalized_predicate = "".join(predicate.lower().split())
    valid = (
        index_row is not None
        and index_row[2] == 1
        and index_row[4] == 1
        and index_columns == columns
        and f"where{normalized_predicate}" in normalized_sql
    )
    if valid:
        return
    duplicate = (await conn.execute(text(duplicate_preflight))).first()
    if duplicate is not None:
        raise RuntimeError(
            f"cannot repair {index_name}: duplicate constrained rows exist"
        )
    if index_row is not None:
        await conn.execute(text(f"DROP INDEX {_sqlite_ident(index_name)}"))
    column_sql = ", ".join(_sqlite_ident(column) for column in columns)
    await conn.execute(
        text(
            f"CREATE UNIQUE INDEX {_sqlite_ident(index_name)} "
            f"ON {_sqlite_ident(table_name)} ({column_sql}) WHERE {predicate}"
        )
    )


async def _require_distinct_active_github_logins(conn) -> None:
    collisions = (await conn.execute(text(
        "SELECT github_login FROM factory_users WHERE removed_at IS NULL "
        "AND lower(github_login) IN ("
        "SELECT lower(github_login) FROM factory_users "
        "WHERE removed_at IS NULL AND github_login IS NOT NULL "
        "GROUP BY lower(github_login) HAVING count(*) > 1) ORDER BY github_login"
    ))).scalars().all()
    if collisions:
        logins = ", ".join(repr(login) for login in collisions)
        raise RuntimeError(
            f"Case-insensitive GitHub login collision: {logins}. "
            "Remove a duplicate through the users API on the previous version, then retry the upgrade."
        )


_ACTIVE_GITHUB_LOGIN_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uix_factory_users_active_login "
    "ON factory_users (lower(github_login)) WHERE removed_at IS NULL"
)


async def _sqlite_migrate_factory_users(conn, columns: set[str]) -> None:
    ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='factory_users'"))
    replacement = re.sub(
        r',\s*(?:CONSTRAINT\s+"?\w+"?\s+)?UNIQUE\s*\(\s*"?github_login"?\s*\)',
        "", ddl, flags=re.IGNORECASE,
    )
    rebuild = replacement != ddl
    if rebuild:
        # Keep IDs and inbound foreign keys while removing SQLite's inline UNIQUE constraint.
        await conn.commit()
        await conn.execute(text("PRAGMA foreign_keys=OFF"))
        await conn.commit()
    try:
        if rebuild:
            await conn.execute(text("BEGIN IMMEDIATE"))
        await _require_distinct_active_github_logins(conn)
        if rebuild:
            artifacts = (await conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE tbl_name='factory_users' "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            ))).scalars().all()
            await conn.execute(text("CREATE TABLE factory_users_upgrade " + replacement[replacement.index("("):]))
            names = ", ".join(_sqlite_ident(name) for name in sorted(columns))
            await conn.execute(text(f"INSERT INTO factory_users_upgrade ({names}) SELECT {names} FROM factory_users"))
            await conn.execute(text("DROP TABLE factory_users"))
            await conn.execute(text("ALTER TABLE factory_users_upgrade RENAME TO factory_users"))
            for statement in artifacts:
                await conn.execute(text(statement))
        if "last_signed_in_at" not in columns:
            await conn.execute(text("ALTER TABLE factory_users ADD COLUMN last_signed_in_at DATETIME"))
        if "browser_actor_admission" not in columns:
            await conn.execute(text("ALTER TABLE factory_users ADD COLUMN browser_actor_admission INTEGER NOT NULL DEFAULT 0"))
        await conn.execute(text(_ACTIVE_GITHUB_LOGIN_INDEX))
        if rebuild:
            await conn.commit()
    finally:
        if rebuild:
            await conn.rollback()
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.commit()


async def _sqlite_migrate_user_session_clients(conn) -> None:
    from app.models.database import USER_SESSION_CLIENT_CHECK

    ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='user_sessions'"))
    if ddl is None:
        return
    updated = re.sub(
        r"client\s+IN\s*\(\s*'browser'\s*,\s*'device'\s*\)",
        USER_SESSION_CLIENT_CHECK, ddl, flags=re.IGNORECASE,
    )
    if updated == ddl:
        return

    # SQLite cannot alter an inline CHECK. Keep the existing rows, index and trigger definitions.
    async with conn.begin_nested():
        artifacts = (await conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE tbl_name='user_sessions' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        ))).scalars().all()
        await conn.execute(text("CREATE TABLE user_sessions_upgrade " + updated[updated.index("("):]))
        await conn.execute(text("INSERT INTO user_sessions_upgrade SELECT * FROM user_sessions"))
        await conn.execute(text("DROP TABLE user_sessions"))
        await conn.execute(text("ALTER TABLE user_sessions_upgrade RENAME TO user_sessions"))
        for statement in artifacts:
            await conn.execute(text(statement))


def _canonical_payload_fingerprint(payload: dict) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


async def _sqlite_migrate_work_item_admissions(conn) -> None:
    columns = await _sqlite_columns(conn, "github_work_items")
    if not {"scope_id", "issue_number"} <= columns:
        return
    if "milestone_replaced_at" not in columns:
        await conn.execute(text(
            "ALTER TABLE github_work_items ADD COLUMN milestone_replaced_at DATETIME"))
        columns.add("milestone_replaced_at")
    ddl = await conn.scalar(text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='github_work_items'"))
    current_ddl = re.sub(
        r',\s*CONSTRAINT\s+"?uix_scope_issue"?\s+UNIQUE\s*\(\s*"?scope_id"?\s*,\s*"?issue_number"?\s*\)',
        "", ddl, flags=re.IGNORECASE,
    )
    rebuild = current_ddl != ddl
    if rebuild:
        # Keep the same row IDs and inbound references when removing SQLite's inline unique constraint.
        await conn.commit()
        await conn.execute(text("PRAGMA foreign_keys=OFF"))
        await conn.commit()
    try:
        if rebuild:
            await conn.execute(text("BEGIN IMMEDIATE"))
            artifacts = (await conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE tbl_name='github_work_items' "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            ))).scalars().all()
            await conn.execute(text("CREATE TABLE github_work_items_admissions " + current_ddl[current_ddl.index("("):]))
            names = ", ".join(_sqlite_ident(name) for name in sorted(columns))
            await conn.execute(text(
                f"INSERT INTO github_work_items_admissions ({names}) SELECT {names} FROM github_work_items"))
            await conn.execute(text("DROP TABLE github_work_items"))
            await conn.execute(text("ALTER TABLE github_work_items_admissions RENAME TO github_work_items"))
            for statement in artifacts:
                await conn.execute(text(statement))
        await _sqlite_ensure_unique_partial_index(
            conn, table_name="github_work_items", index_name="uix_scope_issue_current",
            columns=("scope_id", "issue_number"), predicate="milestone_replaced_at IS NULL",
            duplicate_preflight="SELECT 1 FROM github_work_items WHERE milestone_replaced_at IS NULL "
                                "GROUP BY scope_id, issue_number HAVING COUNT(*) > 1 LIMIT 1",
        )
        if rebuild:
            await conn.commit()
    finally:
        if rebuild:
            await conn.rollback()
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.commit()


def _historical_approval_payload(payload: dict, body_markdown: str) -> dict:
    summary = payload.get("summary")
    if not isinstance(summary, str):
        summary = body_markdown
    plan_metadata = payload.get("plan_metadata")
    if not isinstance(plan_metadata, dict):
        plan_metadata = {}
    return {
        "plan_metadata": plan_metadata,
        "summary": summary.strip(),
    }


async def _sqlite_reconcile_historical_approvals(conn) -> bool:
    required_columns = {
        "github_work_items": {
            "id",
            "scope_id",
            "owner_slot_id",
            "dispatch_nonce",
            "approval_round_count",
            "status_note",
        },
        "team_github_scopes": {"id", "preset_id"},
        "agent_team_slots": {"id", "preset_id", "position", "enabled"},
        "mail_team_members": {"id", "team_slot_id", "updated_at"},
        "mail_messages": {
            "id",
            "kind",
            "sender_member_id",
            "recipient_member_id",
            "thread_root_id",
            "payload",
            "request_status",
            "body_markdown",
        },
    }
    for table_name, columns in required_columns.items():
        if not columns <= await _sqlite_columns(conn, table_name):
            return False

    items = (
        await conn.execute(
            text(
                """
                SELECT item.id,
                       item.dispatch_nonce,
                       item.approval_round_count,
                       owner.id AS owner_member_id,
                       leader.id AS leader_member_id
                FROM github_work_items AS item
                JOIN team_github_scopes AS scope ON scope.id = item.scope_id
                JOIN mail_team_members AS owner
                  ON owner.id = (
                      SELECT candidate.id
                      FROM mail_team_members AS candidate
                      WHERE candidate.team_slot_id = item.owner_slot_id
                      ORDER BY candidate.updated_at DESC, candidate.id DESC
                      LIMIT 1
                  )
                JOIN agent_team_presets AS preset
                  ON preset.id = scope.preset_id
                JOIN agent_team_slots AS leader_slot
                  ON leader_slot.id = preset.leader_slot_id
                 AND leader_slot.preset_id = preset.id
                 AND leader_slot.enabled = 1
                JOIN mail_team_members AS leader
                  ON leader.id = (
                      SELECT candidate.id
                      FROM mail_team_members AS candidate
                      WHERE candidate.team_slot_id = leader_slot.id
                      ORDER BY candidate.updated_at DESC, candidate.id DESC
                      LIMIT 1
                  )
                WHERE item.dispatch_nonce IS NOT NULL
                  AND item.approval_round_count >= 1
                """
            )
        )
    ).mappings().all()

    for item in items:
        existing = (
            await conn.execute(
                text(
                    """
                    SELECT id
                    FROM github_approval_requests
                    WHERE work_item_id = :work_item_id
                      AND status = 'pending'
                    LIMIT 1
                    """
                ),
                {"work_item_id": item["id"]},
            )
        ).first()
        if existing is not None:
            continue
        roots = (
            await conn.execute(
                text(
                    """
                    SELECT id, payload, body_markdown
                    FROM mail_messages
                    WHERE kind = 'context_request'
                      AND thread_root_id IS NULL
                      AND sender_member_id = :owner_member_id
                      AND recipient_member_id = :leader_member_id
                      AND request_status = 'pending'
                    ORDER BY id
                    """
                ),
                {
                    "owner_member_id": item["owner_member_id"],
                    "leader_member_id": item["leader_member_id"],
                },
            )
        ).mappings().all()
        matches: list[tuple[int, dict]] = []
        for root in roots:
            payload = root["payload"]
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (TypeError, ValueError):
                    continue
            if not isinstance(payload, dict):
                continue
            if (
                payload.get("work_item_id") == item["id"]
                and payload.get("dispatch_nonce") == item["dispatch_nonce"]
                and payload.get("approval_round") == item["approval_round_count"]
            ):
                matches.append((root["id"], payload))

        if len(matches) == 1:
            request_message_id, payload = matches[0]
            root = next(root for root in roots if root["id"] == request_message_id)
            await conn.execute(
                text(
                    """
                    INSERT INTO github_approval_requests (
                        work_item_id,
                        request_kind,
                        dispatch_nonce,
                        approval_round,
                        owner_member_id,
                        leader_member_id,
                        request_message_id,
                        request_fingerprint,
                        status,
                        created_at
                    ) VALUES (
                        :work_item_id,
                        'initial_plan',
                        :dispatch_nonce,
                        :approval_round,
                        :owner_member_id,
                        :leader_member_id,
                        :request_message_id,
                        :request_fingerprint,
                        'pending',
                        CURRENT_TIMESTAMP
                    )
                    """
                ),
                {
                    "work_item_id": item["id"],
                    "dispatch_nonce": item["dispatch_nonce"],
                    "approval_round": item["approval_round_count"],
                    "owner_member_id": item["owner_member_id"],
                    "leader_member_id": item["leader_member_id"],
                    "request_message_id": request_message_id,
                    "request_fingerprint": _canonical_payload_fingerprint(
                        _historical_approval_payload(payload, root["body_markdown"])
                    ),
                },
            )
        elif len(matches) > 1:
            await conn.execute(
                text(
                    "UPDATE mail_messages SET request_status = 'superseded' "
                    "WHERE id IN (" + ", ".join(str(match[0]) for match in matches) + ")"
                )
            )
            await conn.execute(
                text(
                    """
                    UPDATE github_work_items
                    SET status_note = :status_note
                    WHERE id = :work_item_id
                    """
                ),
                {
                    "work_item_id": item["id"],
                    "status_note": (
                        "Multiple current approval requests were found during migration; "
                        "submit one fresh approval request."
                    ),
                },
            )

    return True


_APPROVAL_RECONCILIATION_MIGRATION = "pr1_historical_approval_reconciliation"


async def _ensure_compat_migration_table(conn) -> None:
    # The bookkeeping name is shared by upgrades from earlier releases.
    timestamp_type = "TIMESTAMP" if conn.dialect.name == "postgresql" else "DATETIME"
    await conn.execute(text(
        "CREATE TABLE IF NOT EXISTS deck_compat_migrations ("
        f"name VARCHAR PRIMARY KEY, applied_at {timestamp_type} NOT NULL)"
    ))


async def record_compat_migration(conn, name: str, *, if_absent: bool = False) -> bool:
    """Record an applied migration or claim it atomically inside the caller's transaction."""
    statement = (
        "INSERT INTO deck_compat_migrations (name, applied_at) "
        "VALUES (:name, CURRENT_TIMESTAMP)"
    )
    if if_absent:
        await _ensure_compat_migration_table(conn)
        statement += " ON CONFLICT (name) DO NOTHING RETURNING name"
    result = await conn.execute(text(statement), {"name": name})
    return not if_absent or result.first() is not None


async def _sqlite_approval_reconciliation_pending(conn) -> bool:
    await _ensure_compat_migration_table(conn)
    return (
        await conn.execute(
            text(
                "SELECT 1 FROM deck_compat_migrations WHERE name = :name"
            ),
            {"name": _APPROVAL_RECONCILIATION_MIGRATION},
        )
    ).first() is None


async def _sqlite_has_unique_repo_id_index(conn) -> bool:
    result = await conn.execute(text("PRAGMA index_list(mail_team_members)"))
    for row in result.fetchall():
        index_name = row[1]
        is_unique = bool(row[2])
        if not is_unique:
            continue
        info = await conn.execute(text(f"PRAGMA index_info({_sqlite_ident(index_name)})"))
        if [index_row[2] for index_row in info.fetchall()] == ["repo_id"]:
            return True
    return False


async def _sqlite_agent_team_slots_has_unique_preset_repo_index(conn) -> bool:
    result = await conn.execute(text("PRAGMA index_list(agent_team_slots)"))
    for row in result.fetchall():
        index_name = row[1]
        is_unique = bool(row[2])
        if not is_unique:
            continue
        info = await conn.execute(text(f"PRAGMA index_info({_sqlite_ident(index_name)})"))
        if [index_row[2] for index_row in info.fetchall()] == ["preset_id", "repo_id"]:
            return True
    return False


async def _sqlite_rebuild_mail_team_members(conn, columns: set[str]) -> None:
    """Replace the legacy repo-unique table without losing referencing rows."""
    await conn.commit()
    await conn.execute(text("PRAGMA foreign_keys=OFF"))
    await conn.commit()

    identity_expr = (
        "COALESCE(NULLIF(identity_key, ''), 'repo:' || repo_id)"
        if "identity_key" in columns
        else "'repo:' || repo_id"
    )
    participant_kind_expr = (
        "COALESCE(NULLIF(participant_kind, ''), 'repo')"
        if "participant_kind" in columns
        else "'repo'"
    )
    team_preset_expr = "team_preset_id" if "team_preset_id" in columns else "NULL"
    team_slot_expr = "team_slot_id" if "team_slot_id" in columns else "NULL"
    last_inbox_expr = (
        "last_inbox_checked_at" if "last_inbox_checked_at" in columns else "NULL"
    )

    await conn.execute(text("DROP TABLE IF EXISTS mail_team_members_new"))
    await conn.execute(
        text(
            """
            CREATE TABLE mail_team_members_new (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                identity_key VARCHAR NOT NULL,
                repo_id VARCHAR NOT NULL,
                repo_path VARCHAR NOT NULL,
                repo_name VARCHAR NOT NULL,
                display_name VARCHAR NOT NULL,
                participant_kind VARCHAR NOT NULL,
                team_preset_id INTEGER,
                team_slot_id INTEGER,
                role VARCHAR,
                charter VARCHAR,
                last_inbox_checked_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY(team_preset_id) REFERENCES agent_team_presets (id) ON DELETE SET NULL,
                FOREIGN KEY(team_slot_id) REFERENCES agent_team_slots (id) ON DELETE SET NULL
            )
            """
        )
    )
    await conn.execute(
        text(
            f"""
            INSERT INTO mail_team_members_new (
                id,
                identity_key,
                repo_id,
                repo_path,
                repo_name,
                display_name,
                participant_kind,
                team_preset_id,
                team_slot_id,
                role,
                charter,
                last_inbox_checked_at,
                created_at,
                updated_at
            )
            SELECT
                id,
                {identity_expr},
                repo_id,
                repo_path,
                repo_name,
                display_name,
                {participant_kind_expr},
                {team_preset_expr},
                {team_slot_expr},
                role,
                charter,
                {last_inbox_expr},
                created_at,
                updated_at
            FROM mail_team_members
            """
        )
    )
    await conn.execute(text("DROP TABLE mail_team_members"))
    await conn.execute(text("ALTER TABLE mail_team_members_new RENAME TO mail_team_members"))
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX ix_mail_team_members_identity_key "
            "ON mail_team_members (identity_key)"
        )
    )
    await conn.execute(text("CREATE INDEX ix_mail_team_members_repo_id ON mail_team_members (repo_id)"))
    await conn.execute(
        text("CREATE INDEX ix_mail_team_members_team_preset_id ON mail_team_members (team_preset_id)")
    )
    await conn.execute(
        text("CREATE INDEX ix_mail_team_members_team_slot_id ON mail_team_members (team_slot_id)")
    )
    await conn.commit()
    await conn.execute(text("PRAGMA foreign_keys=ON"))
    await conn.commit()


async def _sqlite_rebuild_agent_team_slots(conn, columns: set[str]) -> None:
    """Replace the legacy same-repo-unique slots table without losing slot ids."""
    await conn.commit()
    await conn.execute(text("PRAGMA foreign_keys=OFF"))
    await conn.commit()

    bootstrap_expr = "bootstrap_prompt" if "bootstrap_prompt" in columns else "NULL"
    language_expr = "COALESCE(controlled_language_enabled, 1)" if "controlled_language_enabled" in columns else "1"
    launch_mode_expr = "COALESCE(NULLIF(launch_mode, ''), 'plain')" if "launch_mode" in columns else "'plain'"
    launch_options_expr = "launch_options" if "launch_options" in columns else "NULL"
    trust_status_expr = "workspace_trust_status" if "workspace_trust_status" in columns else "NULL"
    trust_target_expr = "workspace_trust_target" if "workspace_trust_target" in columns else "NULL"
    capability_expr = "capability_tier" if "capability_tier" in columns else "NULL"
    enabled_expr = "COALESCE(enabled, 1)" if "enabled" in columns else "1"

    await conn.execute(text("DROP TABLE IF EXISTS agent_team_slots_new"))
    await conn.execute(
        text(
            """
            CREATE TABLE agent_team_slots_new (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                preset_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                display_name VARCHAR NOT NULL,
                provider VARCHAR NOT NULL,
                repo_id VARCHAR NOT NULL,
                repo_path VARCHAR NOT NULL,
                repo_name VARCHAR NOT NULL,
                role VARCHAR,
                charter VARCHAR,
                bootstrap_prompt VARCHAR,
                controlled_language_enabled BOOLEAN DEFAULT 1 NOT NULL,
                launch_mode VARCHAR NOT NULL,
                launch_options JSON,
                workspace_trust_status VARCHAR,
                workspace_trust_target VARCHAR,
                capability_tier VARCHAR,
                enabled BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY(preset_id) REFERENCES agent_team_presets (id) ON DELETE CASCADE
            )
            """
        )
    )
    await conn.execute(
        text(
            f"""
            INSERT INTO agent_team_slots_new (
                id,
                preset_id,
                position,
                display_name,
                provider,
                repo_id,
                repo_path,
                repo_name,
                role,
                charter,
                bootstrap_prompt,
                controlled_language_enabled,
                launch_mode,
                launch_options,
                workspace_trust_status,
                workspace_trust_target,
                capability_tier,
                enabled,
                created_at,
                updated_at
            )
            SELECT
                id,
                preset_id,
                position,
                display_name,
                provider,
                repo_id,
                repo_path,
                repo_name,
                role,
                charter,
                {bootstrap_expr},
                {language_expr},
                {launch_mode_expr},
                {launch_options_expr},
                {trust_status_expr},
                {trust_target_expr},
                {capability_expr},
                {enabled_expr},
                created_at,
                updated_at
            FROM agent_team_slots
            """
        )
    )
    await conn.execute(text("DROP TABLE agent_team_slots"))
    await conn.execute(text("ALTER TABLE agent_team_slots_new RENAME TO agent_team_slots"))
    await conn.execute(
        text("CREATE INDEX ix_agent_team_slots_preset_id ON agent_team_slots (preset_id)")
    )
    await conn.execute(text("CREATE INDEX ix_agent_team_slots_repo_id ON agent_team_slots (repo_id)"))
    await conn.commit()
    await conn.execute(text("PRAGMA foreign_keys=ON"))
    await conn.commit()


_COMPLETE_REPOSITORY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def _scope_event_changes_repository(snapshot, before, after) -> bool:
    """Treat a redacted identity as a change unless the ledger proves it was unchanged."""
    changed_fields = (snapshot or {}).get("scope_changed_fields") or []
    for name in ("repo_owner", "repo_name"):
        old, new = str((before or {}).get(name) or ""), str((after or {}).get(name) or "")
        if old.lower() != new.lower():
            return True
        if old != new and not (_COMPLETE_REPOSITORY_NAME.fullmatch(old) and _COMPLETE_REPOSITORY_NAME.fullmatch(new)):
            return True
        if old == new and name in changed_fields:
            return True
    return False


async def _sqlite_migrate_wait_repositories(conn) -> None:
    columns = await _sqlite_columns(conn, "github_milestone_waits")
    if not columns or "repository" in columns:
        return

    from app.models.database import FactoryAuditEvent, GithubMilestoneWait, TeamGithubScope

    # The new column records completion. Roll its DDL back with the backfill
    # if either step fails, including with SQLite's legacy transaction mode.
    async with conn.begin_nested():
        await conn.execute(text("ALTER TABLE github_milestone_waits ADD COLUMN repository VARCHAR"))
        wait_scopes = select(GithubMilestoneWait.scope_id).distinct().subquery()
        scopes = (await conn.execute(
            select(TeamGithubScope.id, TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
            .join(wait_scopes, TeamGithubScope.id == wait_scopes.c.scope_id)
        )).all()
        if not scopes:
            return

        from app.services.factory_projection_service import FactoryReadError, github_identity

        events = (await conn.execute(
            select(FactoryAuditEvent.scope_id, FactoryAuditEvent.context_snapshot, FactoryAuditEvent.before_values,
                   FactoryAuditEvent.after_values)
            .join(wait_scopes, FactoryAuditEvent.scope_id == wait_scopes.c.scope_id)
            .where(FactoryAuditEvent.event_kind == "policy_change",
                   FactoryAuditEvent.source == "agent_teams.update_github_scope",
                   FactoryAuditEvent.action_outcome == "applied")
        )).all()
        # A legacy observation time belongs to GitHub and cannot date the wait relative to a scope move.
        moved = {scope_id for scope_id, snapshot, before, after in events
                 if _scope_event_changes_repository(snapshot, before, after)}
        stamps = []
        for scope in scopes:
            if scope.id in moved:
                continue
            try:
                identity = github_identity(scope)
            except FactoryReadError:
                continue
            stamps.append({"scope_id": scope.id, "repository": f"{identity.owner}/{identity.name}"})
        if stamps:
            await conn.execute(text("UPDATE github_milestone_waits SET repository = :repository "
                                    "WHERE scope_id = :scope_id AND repository IS NULL"), stamps)


async def _sqlite_migrate_snapshot_versions(conn) -> None:
    """#1260: a snapshot version has a purpose (every earlier row is final) and the fingerprint of its records."""
    columns = await _sqlite_columns(conn, "campaign_snapshots")
    if not columns:
        return
    if "purpose" not in columns:
        await conn.execute(text("ALTER TABLE campaign_snapshots ADD COLUMN purpose VARCHAR DEFAULT 'final' NOT NULL"))
    if "fingerprint" not in columns:
        await conn.execute(text("ALTER TABLE campaign_snapshots ADD COLUMN fingerprint VARCHAR"))
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uix_campaign_snapshots_ask ON campaign_snapshots"
        " (campaign_id, fingerprint, calculation_version) WHERE purpose = 'ask'"))


async def _sqlite_migrate_hot_lookup_indexes(conn) -> None:
    """#1717: index the existing Mail, check-history and lifetime-key lookups."""
    indexes = {
        "mail_external_actors": (
            ("ix_mail_external_actors_token_hash", {"token_hash"}, "token_hash"),
            ("ix_mail_external_actors_owner_user_id", {"owner_user_id"}, "owner_user_id"),
            ("ix_mail_external_actors_browser_pool",
             {"browser_user_id", "browser_admission", "revoked_at", "created_at", "id"},
             "browser_user_id, browser_admission, revoked_at, created_at, id"),
        ),
        "mail_agent_sessions": (
            ("ix_mail_agent_sessions_capability_token_hash", {"capability_token_hash"}, "capability_token_hash"),
        ),
        "mail_messages": (
            ("ix_mail_messages_work_item_payload", {"payload"}, """json_extract(payload, '$."work_item_id"')"""),
            ("ix_mail_messages_audience", {"audience_type", "audience_id"}, "audience_type, audience_id"),
            ("ix_mail_messages_campaign_payload", {"payload"},
             """json_extract(payload, '$."kind"'), json_extract(payload, '$."campaign_id"')"""),
        ),
        "github_check_run_history": (
            ("ix_github_check_run_history_scope_head", {"scope_id", "repository", "head_sha"},
             "scope_id, repository, head_sha"),
        ),
        "factory_context_keys": (
            ("ix_factory_context_keys_kind_numeric", {"key_kind", "numeric_id"}, "key_kind, numeric_id"),
        ),
    }
    for table, lookups in indexes.items():
        columns = await _sqlite_columns(conn, table)
        for name, required, expressions in lookups:
            if required <= columns:
                await conn.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {_sqlite_ident(name)} ON {_sqlite_ident(table)} ({expressions})")


async def _backfill_supervisor_mail_actor_provenance(conn) -> None:
    await conn.execute(text(
        "UPDATE mail_external_actors SET was_bound_as_supervisor = TRUE "
        "WHERE was_bound_as_supervisor = FALSE AND id IN ("
        "SELECT supervisor_actor_id FROM agent_team_presets WHERE supervisor_actor_id IS NOT NULL)"
    ))


async def _repair_open_findings_index(conn) -> None:
    """#2408: make an older PostgreSQL database's open-findings index partial, as the model declares it.

    The index used to be unconditional on PostgreSQL, so a resolved finding blocked a later episode. It runs in the
    startup transaction and leaves a partial index alone. The old index already kept one row per kind and subject,
    so recreating it never meets a duplicate. SQLite always had the partial index and is never touched.
    """
    await _make_unique_index_partial(
        conn, "uix_operations_findings_open", "operations_findings (kind, subject) WHERE status = 'open'")


async def _repair_pending_approval_index(conn) -> None:
    """#3211: the same for the index that allows one pending approval request for each work item.

    The old index counted decided requests too, so an item could get only one plan approval in its life.
    """
    await _make_unique_index_partial(
        conn, "uix_github_approval_requests_pending_work_item",
        "github_approval_requests (work_item_id) WHERE status = 'pending'")


async def _make_unique_index_partial(conn, name: str, definition: str) -> None:
    if conn.dialect.name != "postgresql":
        return
    present = await conn.scalar(text(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :name"
    ), {"name": name})
    if present is not None and " WHERE " in present:
        return
    await conn.execute(text(f"DROP INDEX IF EXISTS {name}"))
    await conn.execute(text(f"CREATE UNIQUE INDEX {name} ON {definition}"))


async def _add_host_level_start_ids(conn) -> None:
    """#3439: an older table of host levels gets the column, and each level without an ID gets one that stays."""
    from app.models.database import HostLevel

    if conn.dialect.name == "postgresql":
        await conn.execute(text("ALTER TABLE host_monitoring_levels ADD COLUMN IF NOT EXISTS start_id UUID"))
    elif "start_id" not in await _sqlite_columns(conn, "host_monitoring_levels"):
        await conn.execute(text("ALTER TABLE host_monitoring_levels ADD COLUMN start_id CHAR(32)"))
    levels = HostLevel.__table__
    keys = tuple(levels.primary_key)
    without = levels.c.start_id.is_(None)
    for row in (await conn.execute(select(*keys).where(without))).all():
        same = [key == value for key, value in zip(keys, row, strict=True)]
        await conn.execute(update(levels).where(without, *same).values(start_id=uuid4()))


async def _add_host_gap_start_proven(conn) -> None:
    """#3450: an older gap keeps NULL. Nobody knows its start, so it gives no time."""
    if conn.dialect.name == "postgresql":
        await conn.execute(text("ALTER TABLE host_monitoring_gaps ADD COLUMN IF NOT EXISTS start_proven BOOLEAN"))
    elif "start_proven" not in await _sqlite_columns(conn, "host_monitoring_gaps"):
        await conn.execute(text("ALTER TABLE host_monitoring_gaps ADD COLUMN start_proven BOOLEAN"))


async def _backfill_supervisor_binding_source(conn) -> None:
    unclassified = "supervisor_actor_id IS NOT NULL AND supervisor_binding_source IS NULL"
    has_legacy_bindings = await conn.scalar(text(f"SELECT 1 FROM agent_team_presets WHERE {unclassified} LIMIT 1"))
    if has_legacy_bindings and await record_compat_migration(conn, "v46_team_supervisor_binding_source", if_absent=True):
        await conn.execute(text(
            "UPDATE agent_team_presets SET supervisor_binding_source = 'team' "
            f"WHERE {unclassified}"
        ))


_SUPERVISOR_ATTACHMENT_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_bridge_session_attachments_supervisor_session_id "
    "ON bridge_session_attachments (supervisor_session_id)"
)


async def _run_sqlite_compat_migrations(conn) -> None:
    message_columns = await _sqlite_columns(conn, "maintainer_messages")
    for name, spec in (("urgent", "BOOLEAN DEFAULT FALSE NOT NULL"), ("rate_limited_until", "DATETIME")):
        if message_columns and name not in message_columns:
            await conn.execute(text(f"ALTER TABLE maintainer_messages ADD COLUMN {name} {spec}"))
    attachment_columns = await _sqlite_columns(conn, "bridge_session_attachments")
    if attachment_columns:
        if "supervisor_session_id" not in attachment_columns:
            await conn.execute(text(
                "ALTER TABLE bridge_session_attachments ADD COLUMN supervisor_session_id "
                "INTEGER REFERENCES supervisor_sessions (id)"
            ))
        await conn.execute(text(_SUPERVISOR_ATTACHMENT_INDEX))
    supervisor_columns = await _sqlite_columns(conn, "supervisor_sessions")
    if supervisor_columns and "chat_revision" not in supervisor_columns:
        await conn.execute(text("ALTER TABLE supervisor_sessions ADD COLUMN chat_revision INTEGER"))
    if supervisor_columns and "permission_mode" not in supervisor_columns:
        await conn.execute(text("ALTER TABLE supervisor_sessions ADD COLUMN permission_mode VARCHAR"))
    if supervisor_columns and "stopped_by_admin_id" not in supervisor_columns:
        await conn.execute(text(
            "ALTER TABLE supervisor_sessions ADD COLUMN stopped_by_admin_id INTEGER REFERENCES factory_users (id)"
        ))
    chat_columns = await _sqlite_columns(conn, "conversation_messages")
    if chat_columns and "thread_id" not in chat_columns:
        await conn.execute(text("ALTER TABLE conversation_messages ADD COLUMN thread_id VARCHAR"))
    reconcile_historical_approvals = (
        await _sqlite_approval_reconciliation_pending(conn)
    )
    columns = await _sqlite_columns(conn, "mail_team_members")
    if columns:
        if await _sqlite_has_unique_repo_id_index(conn):
            await _sqlite_rebuild_mail_team_members(conn, columns)
            columns = await _sqlite_columns(conn, "mail_team_members")
        if "identity_key" not in columns:
            await conn.execute(text("ALTER TABLE mail_team_members ADD COLUMN identity_key VARCHAR"))
        if "participant_kind" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE mail_team_members "
                    "ADD COLUMN participant_kind VARCHAR DEFAULT 'repo'"
                )
            )
        if "team_preset_id" not in columns:
            await conn.execute(text("ALTER TABLE mail_team_members ADD COLUMN team_preset_id INTEGER"))
        if "team_slot_id" not in columns:
            await conn.execute(text("ALTER TABLE mail_team_members ADD COLUMN team_slot_id INTEGER"))
        if "last_inbox_checked_at" not in columns:
            await conn.execute(
                text("ALTER TABLE mail_team_members ADD COLUMN last_inbox_checked_at DATETIME")
            )
        await conn.execute(
            text(
                "UPDATE mail_team_members "
                "SET identity_key = 'repo:' || repo_id "
                "WHERE identity_key IS NULL OR identity_key = ''"
            )
        )
        await conn.execute(
            text(
                "UPDATE mail_team_members "
                "SET participant_kind = 'repo' "
                "WHERE participant_kind IS NULL OR participant_kind = ''"
            )
        )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_mail_team_members_identity_key "
                "ON mail_team_members (identity_key)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_mail_team_members_repo_id "
                "ON mail_team_members (repo_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_mail_team_members_team_preset_id "
                "ON mail_team_members (team_preset_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_mail_team_members_team_slot_id "
                "ON mail_team_members (team_slot_id)"
            )
        )

    external_actor_columns = await _sqlite_columns(conn, "mail_external_actors")
    for column, sql_type in (
        ("revoked_at", "DATETIME"), ("revoked_by", "VARCHAR"),
        ("was_bound_as_supervisor", "BOOLEAN DEFAULT 0 NOT NULL"),
        ("browser_user_id", "INTEGER REFERENCES factory_users(id) ON DELETE SET NULL"),
        ("browser_admission", "INTEGER"),
        ("browser_session_id", "INTEGER"),
        ("owner_user_id", "INTEGER REFERENCES factory_users(id) ON DELETE SET NULL"),
    ):
        if external_actor_columns and column not in external_actor_columns:
            await conn.execute(text(f"ALTER TABLE mail_external_actors ADD COLUMN {column} {sql_type}"))

    wake_columns = await _sqlite_columns(conn, "mail_wake_attempts")
    if wake_columns and "resubmitted_at" not in wake_columns:
        await conn.execute(text("ALTER TABLE mail_wake_attempts ADD COLUMN resubmitted_at DATETIME"))

    result = await conn.execute(text("PRAGMA table_info(mail_agent_sessions)"))
    session_columns = {row[1] for row in result.fetchall()}
    if session_columns and "closed_at" not in session_columns:
        await conn.execute(text("ALTER TABLE mail_agent_sessions ADD COLUMN closed_at DATETIME"))
    if session_columns and "team_preset_id" not in session_columns:
        await conn.execute(
            text("ALTER TABLE mail_agent_sessions ADD COLUMN team_preset_id INTEGER")
        )
    if session_columns and "team_slot_id" not in session_columns:
        await conn.execute(text("ALTER TABLE mail_agent_sessions ADD COLUMN team_slot_id INTEGER"))
    if session_columns and "capability_token_hash" not in session_columns:
        await conn.execute(
            text("ALTER TABLE mail_agent_sessions ADD COLUMN capability_token_hash TEXT")
        )
    if session_columns and "bound_pane_pid" not in session_columns:
        await conn.execute(
            text("ALTER TABLE mail_agent_sessions ADD COLUMN bound_pane_pid INTEGER")
        )
    if session_columns and "bound_pane_proc_start" not in session_columns:
        await conn.execute(
            text("ALTER TABLE mail_agent_sessions ADD COLUMN bound_pane_proc_start TEXT")
        )
    if session_columns and "tool_catalog" not in session_columns:
        await conn.execute(text("ALTER TABLE mail_agent_sessions ADD COLUMN tool_catalog VARCHAR"))
    if session_columns and "wake_enabled" not in session_columns:
        await conn.execute(
            text("ALTER TABLE mail_agent_sessions ADD COLUMN wake_enabled BOOLEAN DEFAULT 0 NOT NULL")
        )
        await conn.execute(
            text(
                "UPDATE mail_agent_sessions SET wake_enabled = 1 "
                "WHERE source = 'mcp' AND team_slot_id IS NOT NULL"
            )
        )

    binding_columns = await _sqlite_columns(conn, "agent_pane_bindings")
    for column, definition in (
        ("waiting_input_reason", "VARCHAR"), ("waiting_input_started_at", "DATETIME"),
        ("waiting_input_observed_at", "DATETIME"),
        ("waiting_input_notice_id", "INTEGER REFERENCES mail_messages(id) ON DELETE SET NULL"),
        ("opencode_wait_generation", "BIGINT"), ("opencode_wait_uncertain", "BOOLEAN DEFAULT 0"),
    ):
        if binding_columns and column not in binding_columns:
            await conn.execute(text(f"ALTER TABLE agent_pane_bindings ADD COLUMN {column} {definition}"))

    result = await conn.execute(text("PRAGMA table_info(agent_team_slots)"))
    slot_columns = {row[1] for row in result.fetchall()}
    if slot_columns and await _sqlite_agent_team_slots_has_unique_preset_repo_index(conn):
        await _sqlite_rebuild_agent_team_slots(conn, slot_columns)
        slot_columns = await _sqlite_columns(conn, "agent_team_slots")
    if slot_columns and "bootstrap_prompt" not in slot_columns:
        await conn.execute(
            text("ALTER TABLE agent_team_slots ADD COLUMN bootstrap_prompt VARCHAR")
        )
    if slot_columns and "ui_color" not in slot_columns:
        await conn.execute(text("ALTER TABLE agent_team_slots ADD COLUMN ui_color VARCHAR"))
    if slot_columns and "controlled_language_enabled" not in slot_columns:
        await conn.execute(text(
            "ALTER TABLE agent_team_slots ADD COLUMN controlled_language_enabled BOOLEAN DEFAULT 1 NOT NULL"
        ))
    if slot_columns and "area_labels" not in slot_columns:
        await conn.execute(text("ALTER TABLE agent_team_slots ADD COLUMN area_labels JSON"))
    if slot_columns and "expertise" not in slot_columns:
        await conn.execute(text("ALTER TABLE agent_team_slots ADD COLUMN expertise VARCHAR"))
    for column in ("workspace_trust_status", "workspace_trust_target", "capability_tier"):
        if slot_columns and column not in slot_columns:
            await conn.execute(text(f"ALTER TABLE agent_team_slots ADD COLUMN {column} VARCHAR"))

    result = await conn.execute(text("PRAGMA table_info(agent_team_presets)"))
    preset_columns = {row[1] for row in result.fetchall()}
    if preset_columns:
        from app.models.database import FACTORY_BOOTSTRAP_INDEX, FactoryUser, TeamDirector

        # A compatibility pass can also run against a legacy fixture directly.
        await conn.run_sync(FactoryUser.__table__.create, checkfirst=True)
        await conn.run_sync(FACTORY_BOOTSTRAP_INDEX.create, checkfirst=True)
        await conn.run_sync(TeamDirector.__table__.create, checkfirst=True)
        if "created_by_user_id" not in preset_columns:
            await conn.execute(text(
                "ALTER TABLE agent_team_presets ADD COLUMN created_by_user_id INTEGER "
                "REFERENCES factory_users (id) ON DELETE SET NULL"
            ))
    # #2073 (IH-4b): the acknowledgements table, created through the compatibility pass like the step-1 tables above,
    # so a pass run directly against a legacy database that has scopes creates it too.
    if await _sqlite_columns(conn, "team_github_scopes"):
        from app.models.database import InstallationAcknowledgement

        await conn.run_sync(InstallationAcknowledgement.__table__.create, checkfirst=True)
    if preset_columns and "parent_issue_url" not in preset_columns:
        await conn.execute(text("ALTER TABLE agent_team_presets ADD COLUMN parent_issue_url VARCHAR"))
    if preset_columns and "backlog_milestone" not in preset_columns:
        await conn.execute(text("ALTER TABLE agent_team_presets ADD COLUMN backlog_milestone VARCHAR"))
    if preset_columns and "planned_decisions" not in preset_columns:
        await conn.execute(text("ALTER TABLE agent_team_presets ADD COLUMN planned_decisions JSON"))
    if preset_columns and "autonomy_enabled" not in preset_columns:
        await conn.execute(
            text("ALTER TABLE agent_team_presets ADD COLUMN autonomy_enabled BOOLEAN DEFAULT 0 NOT NULL")
        )
    if preset_columns and "leader_slot_id" not in preset_columns:
        await conn.execute(text("ALTER TABLE agent_team_presets ADD COLUMN leader_slot_id INTEGER"))
    for column in ("leader_ack_timeout_seconds", "leader_ack_max_wait_seconds"):
        if preset_columns and column not in preset_columns:
            await conn.execute(text(f"ALTER TABLE agent_team_presets ADD COLUMN {column} INTEGER"))
    for column, definition in (
        ("mail_request_unanswered_seconds", "INTEGER"),
        ("github_team_idle_timeout_seconds", "INTEGER"),
        ("github_publish_summaries_enabled", "BOOLEAN"),
        ("github_owner_idle_timeout_seconds", "INTEGER"),
        ("github_nudge_grace_seconds", "INTEGER"),
        ("wake_followup_enabled", "BOOLEAN"),
        ("wake_followup_delay_seconds", "INTEGER"),
        ("dispatch_paused", "BOOLEAN DEFAULT 0 NOT NULL"),
        ("dispatch_pause_reason", "VARCHAR"),
        ("dispatch_paused_by", "VARCHAR"),
        ("supervisor_actor_id", "INTEGER REFERENCES mail_external_actors(id) ON DELETE SET NULL"),
        ("supervisor_checked_at", "DATETIME"), ("supervisor_next_check_at", "DATETIME"),
        ("supervisor_note", "VARCHAR"), ("supervisor_grace_seconds", "INTEGER"),
        ("supervisor_observed_status", "VARCHAR"),
        ("supervisor_binding_version", "INTEGER DEFAULT 0 NOT NULL"),
        ("supervisor_binding_source", "VARCHAR"),
        ("supervisor_checkin_via", "VARCHAR DEFAULT 'token' NOT NULL"),
        ("supervisor_last_run_id", "VARCHAR"),
    ):
        if preset_columns and column not in preset_columns:
            await conn.execute(text(f"ALTER TABLE agent_team_presets ADD COLUMN {column} {definition}"))
    if preset_columns and external_actor_columns:
        await _backfill_supervisor_mail_actor_provenance(conn)
    if preset_columns:
        await _backfill_supervisor_binding_source(conn)
        await conn.execute(text(
            "CREATE TABLE IF NOT EXISTS deck_compat_migrations ("
            "name VARCHAR PRIMARY KEY, applied_at DATETIME NOT NULL)"
        ))
        leader_migration = "p04_explicit_leader_assignment"
        applied = (await conn.execute(text(
            "SELECT 1 FROM deck_compat_migrations WHERE name = :name"
        ), {"name": leader_migration})).first()
        if applied is None:
            # Preserve any explicit value and migrate legacy rows once.
            await conn.execute(text(
                "UPDATE agent_team_presets SET leader_slot_id = ("
                "SELECT slot.id FROM agent_team_slots AS slot "
                "WHERE slot.preset_id = agent_team_presets.id AND slot.enabled = 1 "
                "ORDER BY slot.position, slot.id LIMIT 1) "
                "WHERE leader_slot_id IS NULL"
            ))
            await record_compat_migration(conn, leader_migration)

    result = await conn.execute(text("PRAGMA table_info(team_github_scopes)"))
    scope_columns = {row[1] for row in result.fetchall()}
    if scope_columns and "review_hold_label" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN review_hold_label VARCHAR"))
    if scope_columns and "review_causes" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN review_causes JSON"))
    for review_table in ("github_head_reviews", "github_revision_reviews"):
        review_columns = await _sqlite_columns(conn, review_table)
        if review_columns:
            if review_table == "github_head_reviews" and "review_kind" not in review_columns:
                await conn.execute(text(
                    "ALTER TABLE github_head_reviews ADD COLUMN review_kind VARCHAR DEFAULT 'general' NOT NULL"
                ))
            for name, kind in (
                ("cause", "VARCHAR(120)"), ("cause_options", "JSON"),
                ("corrected_head_sha", "VARCHAR(40)"), ("regression_test", "VARCHAR(400)"),
            ):
                if name not in review_columns:
                    await conn.execute(text(f"ALTER TABLE {review_table} ADD COLUMN {name} {kind}"))
    if scope_columns and "delivery_policy" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN delivery_policy JSON DEFAULT '{}' NOT NULL"))
    if scope_columns and "test_suites" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN test_suites JSON DEFAULT '[]'"))
    if scope_columns and "design_review" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN design_review JSON"))
    if scope_columns and "size_exclusion_globs" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN size_exclusion_globs JSON DEFAULT '[]'"))
    if scope_columns and "other_ready_labels" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN other_ready_labels JSON DEFAULT '[]'"))
    if scope_columns and "delivery_policy_revision" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN delivery_policy_revision INTEGER DEFAULT 1 NOT NULL"))
    if scope_columns and "max_concurrent_dispatched" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN max_concurrent_dispatched INTEGER DEFAULT 3 NOT NULL")
        )
    if scope_columns and "max_verification_retries" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN max_verification_retries INTEGER DEFAULT 2 NOT NULL")
        )
    if scope_columns and "max_review_rounds" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN max_review_rounds INTEGER"))
    if scope_columns and "max_auto_merges_per_day" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN max_auto_merges_per_day INTEGER DEFAULT 5 NOT NULL")
        )
    if scope_columns and "max_item_effort_minutes" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN max_item_effort_minutes INTEGER DEFAULT 120 NOT NULL")
        )
    for column, default in (
        ("merge_check_wait_minutes", 60),
        ("effort_extension_cap_minutes", 30),
        ("effort_extension_cap_percent", 25),
        ("max_scope_amendments", 3),
        ("max_scope_amendment_requests", 8),
        ("max_amendment_added_paths", 16),
        ("max_companion_paths", 32),
    ):
        if scope_columns and column not in scope_columns:
            await conn.execute(text(f"ALTER TABLE team_github_scopes ADD COLUMN {column} INTEGER DEFAULT {default} NOT NULL"))
    for column in ("continuation_allowed_reasons", "verifier_roles"):
        if scope_columns and column not in scope_columns:
            await conn.execute(text(f"ALTER TABLE team_github_scopes ADD COLUMN {column} JSON"))
    if scope_columns and "max_plan_estimate_minutes" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN max_plan_estimate_minutes INTEGER"))
    if scope_columns and "initial_paths_required" not in scope_columns:
        await conn.execute(text("ALTER TABLE team_github_scopes ADD COLUMN initial_paths_required BOOLEAN DEFAULT 0 NOT NULL"))
    if scope_columns and "base_ref" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN base_ref VARCHAR DEFAULT 'origin/HEAD' NOT NULL")
        )
    if scope_columns and "builds_out_of_tree" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN builds_out_of_tree BOOLEAN DEFAULT 0 NOT NULL")
        )
    if scope_columns and "build_dir_template" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN build_dir_template VARCHAR DEFAULT 'build'")
        )
    if scope_columns and "build_command_hint" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN build_command_hint VARCHAR")
        )
    if scope_columns and "max_build_parallelism" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN max_build_parallelism INTEGER DEFAULT 4 NOT NULL")
        )
    if scope_columns and "github_auth_mode" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN github_auth_mode VARCHAR DEFAULT 'unknown' NOT NULL")
        )
    if scope_columns and "github_app_installation_id" not in scope_columns:
        await conn.execute(
            text("ALTER TABLE team_github_scopes ADD COLUMN github_app_installation_id INTEGER")
        )
    if scope_columns and "continuation_enabled" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "continuation_enabled BOOLEAN DEFAULT 0 NOT NULL"
            )
        )
    if scope_columns and "max_continuation_revisions" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "max_continuation_revisions INTEGER DEFAULT 6 NOT NULL"
            )
        )
    if scope_columns and "max_continuation_failed_heads" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "max_continuation_failed_heads INTEGER DEFAULT 8 NOT NULL"
            )
        )
    if scope_columns and "max_failed_heads_per_revision" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "max_failed_heads_per_revision INTEGER DEFAULT 2 NOT NULL"
            )
        )
    if scope_columns and "max_scope_paths" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "max_scope_paths INTEGER DEFAULT 32 NOT NULL"
            )
        )
    if scope_columns and "max_scope_commands" not in scope_columns:
        await conn.execute(
            text(
                "ALTER TABLE team_github_scopes ADD COLUMN "
                "max_scope_commands INTEGER DEFAULT 16 NOT NULL"
            )
        )

    result = await conn.execute(text("PRAGMA table_info(github_work_items)"))
    work_item_columns = {row[1] for row in result.fetchall()}
    if work_item_columns and "review_round_state" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN review_round_state JSON"))
    if work_item_columns and "dispatch_priority" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatch_priority INTEGER"))
    if work_item_columns and "issue_difficulty" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN issue_difficulty VARCHAR"))
    if work_item_columns and "attention_disposition" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN attention_disposition JSON"))
    if work_item_columns and "design_reference" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN design_reference JSON"))
    if work_item_columns and "design_reference_observed" not in work_item_columns:
        await conn.execute(text(
            "ALTER TABLE github_work_items ADD COLUMN design_reference_observed BOOLEAN DEFAULT 0"
        ))
    if work_item_columns and "issue_difficulty_provenance" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN issue_difficulty_provenance JSON"))
    if work_item_columns and "status_note" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN status_note VARCHAR"))
    if work_item_columns and "initial_paths_readiness" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN initial_paths_readiness JSON"))
    if work_item_columns and "workspace_wait_reason" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN workspace_wait_reason VARCHAR"))
    if work_item_columns and "checks_unavailable_since" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN checks_unavailable_since DATETIME"))
    if work_item_columns and "checks_unavailable_reason" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN checks_unavailable_reason VARCHAR"))
    if work_item_columns and "checks_unavailable_head_sha" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN checks_unavailable_head_sha VARCHAR"))
    if work_item_columns and "auto_merged_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN auto_merged_at DATETIME"))
    if work_item_columns and "last_verified_sha" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN last_verified_sha VARCHAR"))
    if work_item_columns and "verification_head_sha" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN verification_head_sha VARCHAR"))
    if work_item_columns and "verification_started_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN verification_started_at DATETIME"))
    if work_item_columns and "merge_wait_head_sha" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN merge_wait_head_sha VARCHAR"))
    if work_item_columns and "merge_wait_started_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN merge_wait_started_at DATETIME"))
    if work_item_columns and "dispatched_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatched_at DATETIME"))
    if work_item_columns and "ack_received_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN ack_received_at DATETIME"))
    if work_item_columns and "last_nudge_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN last_nudge_at DATETIME"))
    if work_item_columns and "retry_requested_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN retry_requested_at DATETIME"))
    if work_item_columns and "brief_delivery_nudge_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN brief_delivery_nudge_at DATETIME"))
    if work_item_columns and "brief_delivery_nudge_count" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN brief_delivery_nudge_count INTEGER"))
    if work_item_columns and "brief_message_id" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN brief_message_id INTEGER"))
    if work_item_columns and "ack_approver_member_id" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN ack_approver_member_id INTEGER"))
    if work_item_columns and "ack_evidence_message_id" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN ack_evidence_message_id INTEGER"))
    if work_item_columns and "dispatch_nonce" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatch_nonce VARCHAR"))
    if work_item_columns and "dispatch_attempt" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatch_attempt INTEGER DEFAULT 0 NOT NULL"))
    if work_item_columns and "ack_enforcement_epoch" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN ack_enforcement_epoch INTEGER"))
    if work_item_columns and "ack_approval_round" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN ack_approval_round INTEGER"))
    if work_item_columns and "dispatch_head_ref" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatch_head_ref VARCHAR"))
    if work_item_columns and "dispatch_base_ref" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN dispatch_base_ref VARCHAR"))
    if work_item_columns and "active_scope_revision" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN "
                "active_scope_revision INTEGER DEFAULT 0 NOT NULL"
            )
        )
    if work_item_columns and "attempt_phase" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN "
                "attempt_phase VARCHAR DEFAULT 'implementation' NOT NULL"
            )
        )
    if work_item_columns and "diagnostic_retry_count" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN "
                "diagnostic_retry_count INTEGER DEFAULT 0 NOT NULL"
            )
        )
    if work_item_columns and "diagnostic_last_verified_sha" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN "
                "diagnostic_last_verified_sha VARCHAR"
            )
        )
    if work_item_columns and "continuation_nudged_at" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN continuation_nudged_at DATETIME"
            )
        )
    if work_item_columns and "recovery_escalated_at" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN recovery_escalated_at DATETIME"))
    for column, definition in (
        ("effort_estimate_minutes", "INTEGER"),
        ("effort_limit_minutes", "INTEGER"),
        ("effort_elapsed_seconds", "INTEGER DEFAULT 0 NOT NULL"),
        ("effort_last_tick_at", "DATETIME"),
        ("effort_extension_minutes", "INTEGER DEFAULT 0 NOT NULL"),
        ("effort_extension_decided_at", "DATETIME"),
        ("effort_extension_reason", "VARCHAR"),
        ("summary_comment_id", "BIGINT"),
        ("summary_comment_author", "VARCHAR"),
        ("summary_published_digest", "VARCHAR"),
        ("summary_published_head_sha", "VARCHAR"),
        ("summary_published_status", "VARCHAR"),
        ("summary_published_at", "DATETIME"),
        ("summary_publish_claim_at", "DATETIME"),
        ("handoff_expires_at", "DATETIME"),
        ("first_brief_at", "DATETIME"),
        ("unstarted_attempt", "INTEGER"),
        ("dependency_hold", "JSON"),
        ("dependency_checked_at", "DATETIME"),
    ):
        if work_item_columns and column not in work_item_columns:
            await conn.execute(text(f"ALTER TABLE github_work_items ADD COLUMN {column} {definition}"))
    if work_item_columns and "continuation_activated_at" not in work_item_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_work_items ADD COLUMN "
                "continuation_activated_at DATETIME"
            )
        )

    if work_item_columns and "delivery_policy" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN delivery_policy JSON"))
    if work_item_columns and "delivery_policy_revision" not in work_item_columns:
        await conn.execute(text("ALTER TABLE github_work_items ADD COLUMN delivery_policy_revision INTEGER"))

    workspace_columns = await _sqlite_columns(conn, "github_workspaces")
    if workspace_columns and "lease_token" not in workspace_columns:
        await conn.execute(text("ALTER TABLE github_workspaces ADD COLUMN lease_token VARCHAR"))
    if workspace_columns and "push_token_expires_at" not in workspace_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_workspaces "
                "ADD COLUMN push_token_expires_at DATETIME"
            )
        )
    if workspace_columns and "leased_owner_pid" not in workspace_columns:
        await conn.execute(text("ALTER TABLE github_workspaces ADD COLUMN leased_owner_pid INTEGER"))
    if workspace_columns and "leased_owner_proc_start" not in workspace_columns:
        await conn.execute(text("ALTER TABLE github_workspaces ADD COLUMN leased_owner_proc_start VARCHAR"))
    if workspace_columns and "lease_last_owner_contact_at" not in workspace_columns:
        await conn.execute(
            text("ALTER TABLE github_workspaces ADD COLUMN lease_last_owner_contact_at DATETIME")
        )
    if workspace_columns and "lease_release_reminded_at" not in workspace_columns:
        await conn.execute(
            text("ALTER TABLE github_workspaces ADD COLUMN lease_release_reminded_at DATETIME")
        )

    for name, definition in (
        ("lease_release_reminder_count", "INTEGER DEFAULT 0 NOT NULL"),
        ("lease_release_reminder_started_at", "DATETIME"),
    ):
        if workspace_columns and name not in workspace_columns:
            await conn.execute(text(f"ALTER TABLE github_workspaces ADD COLUMN {name} {definition}"))

    coordination_columns = await _sqlite_columns(conn, "github_backlog_coordination")
    for name, definition in (
        ("policy_revision", "INTEGER DEFAULT 1 NOT NULL"),
        ("assessment_revision", "INTEGER DEFAULT 0 NOT NULL"),
        ("last_assessment_token_hash", "VARCHAR"),
    ):
        if coordination_columns and name not in coordination_columns:
            await conn.execute(text(f"ALTER TABLE github_backlog_coordination ADD COLUMN {name} {definition}"))

    result = await conn.execute(text("PRAGMA table_info(agent_team_launch_items)"))
    launch_item_columns = {row[1] for row in result.fetchall()}
    if launch_item_columns and "message" not in launch_item_columns:
        await conn.execute(
            text("ALTER TABLE agent_team_launch_items ADD COLUMN message VARCHAR")
        )
    if launch_item_columns and "block_code" not in launch_item_columns:
        await conn.execute(
            text("ALTER TABLE agent_team_launch_items ADD COLUMN block_code VARCHAR")
        )

    result = await conn.execute(text("PRAGMA table_info(mail_messages)"))
    message_columns = {row[1] for row in result.fetchall()}
    if message_columns and "sender_type" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN sender_type VARCHAR"))
    if message_columns and "sender_actor_id" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN sender_actor_id INTEGER"))
    if message_columns and "approval_round" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN approval_round INTEGER"))
    if message_columns and "decision" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN decision VARCHAR"))
    if message_columns and "delivery_key" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN delivery_key VARCHAR"))
    if message_columns and "audience_type" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN audience_type VARCHAR"))
    if message_columns and "audience_id" not in message_columns:
        await conn.execute(text("ALTER TABLE mail_messages ADD COLUMN audience_id VARCHAR"))
    if message_columns:
        await _sqlite_ensure_unique_partial_index(
            conn,
            table_name="mail_messages",
            index_name="ix_mail_messages_delivery_key",
            columns=("delivery_key",),
            predicate="delivery_key IS NOT NULL",
            duplicate_preflight=(
                "SELECT delivery_key FROM mail_messages "
                "WHERE delivery_key IS NOT NULL GROUP BY delivery_key "
                "HAVING COUNT(*) > 1 LIMIT 1"
            ),
        )

    await _sqlite_create_approval_tables(conn)
    revision_columns = await _sqlite_columns(conn, "github_attempt_scope_revisions")
    for column, definition in (
        ("origin_kind", "VARCHAR NOT NULL DEFAULT 'continuation'"),
        ("amendment_base_paths", "JSON NOT NULL DEFAULT '[]'"),
        ("amendment_added_paths", "JSON NOT NULL DEFAULT '[]'"),
        ("previous_scope_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("previous_initial_ack_at", "DATETIME"),
        ("initial_ack_restored", "BOOLEAN"),
    ):
        if revision_columns and column not in revision_columns:
            await conn.execute(text(
                f"ALTER TABLE github_attempt_scope_revisions ADD COLUMN {column} {definition}"
            ))
    if revision_columns and "submitted_head_sha" not in revision_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_attempt_scope_revisions "
                "ADD COLUMN submitted_head_sha VARCHAR"
            )
        )
    if revision_columns and "submitted_at" not in revision_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_attempt_scope_revisions "
                "ADD COLUMN submitted_at DATETIME"
            )
        )
    if revision_columns and "cancelled_at" not in revision_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_attempt_scope_revisions "
                "ADD COLUMN cancelled_at DATETIME"
            )
        )
    if revision_columns and "cancellation_reason" not in revision_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_attempt_scope_revisions "
                "ADD COLUMN cancellation_reason TEXT"
            )
        )
    if revision_columns and "recovery_checkpoint_stage" not in revision_columns:
        await conn.execute(
            text(
                "ALTER TABLE github_attempt_scope_revisions "
                "ADD COLUMN recovery_checkpoint_stage VARCHAR"
            )
        )
    approval_columns = await _sqlite_columns(conn, "github_approval_requests")
    for column in ("leader_ack_reminded_at", "leader_activity_extended_at"):
        if approval_columns and column not in approval_columns:
            await conn.execute(text(f"ALTER TABLE github_approval_requests ADD COLUMN {column} DATETIME"))
    await _sqlite_ensure_unique_partial_index(
        conn,
        table_name="github_approval_requests",
        index_name="uix_github_approval_requests_pending_work_item",
        columns=("work_item_id",),
        predicate="status = 'pending'",
        duplicate_preflight=(
            "SELECT work_item_id FROM github_approval_requests "
            "WHERE status = 'pending' GROUP BY work_item_id "
            "HAVING COUNT(*) > 1 LIMIT 1"
        ),
    )
    if reconcile_historical_approvals:
        reconciliation_complete = await _sqlite_reconcile_historical_approvals(conn)
        if reconciliation_complete:
            await conn.execute(
                text(
                    "INSERT OR IGNORE INTO deck_compat_migrations "
                    "(name, applied_at) VALUES (:name, CURRENT_TIMESTAMP)"
                ),
                {"name": _APPROVAL_RECONCILIATION_MIGRATION},
            )
    if {"pr_number", "retry_requested_at"} <= work_item_columns:
        await conn.execute(
            text(
                "UPDATE github_work_items SET retry_requested_at = NULL "
                "WHERE pr_number IS NOT NULL AND retry_requested_at IS NOT NULL"
            )
        )
    await _sqlite_migrate_work_item_admissions(conn)
    # R01: context keys belong to one resource lifetime. Legacy key rows stay
    # active for their current resource; deletion retires them from now on.
    key_columns = await _sqlite_columns(conn, "factory_context_keys")
    if key_columns and "retired_at" not in key_columns:
        await conn.execute(text(
            "ALTER TABLE factory_context_keys ADD COLUMN retired_at DATETIME"))
    if key_columns:
        from app.models.database import _install_context_key_lifetime_ddl

        await conn.run_sync(lambda sync_conn: _install_context_key_lifetime_ddl(None, sync_conn))
        # #1298: every team has an active context key, which names its lifetime. One statement, so it is atomic. A repeat
        # finds no team without a key. Existing and retired keys are not touched.
        if await _sqlite_columns(conn, "agent_team_presets"):
            await conn.execute(text(
                "INSERT INTO factory_context_keys (key_kind, numeric_id, context_key, created_at) "
                "SELECT 'team', p.id, 'team:' || p.id || ':' || strftime('%Y%m%d%H%M%S', 'now') || printf('%06d', abs(random()) % 1000000), "
                "CURRENT_TIMESTAMP FROM agent_team_presets p WHERE NOT EXISTS ("
                "SELECT 1 FROM factory_context_keys k WHERE k.key_kind = 'team' AND k.numeric_id = p.id AND k.retired_at IS NULL)"))
    # C12: install the stable forward-coverage marker and import the observed
    # work state once. A later run finds the marker and changes nothing.
    audit_columns = await _sqlite_columns(conn, "factory_audit_events")
    if audit_columns and "via" not in audit_columns:
        await conn.execute(text("ALTER TABLE factory_audit_events ADD COLUMN via VARCHAR"))
    if audit_columns and "actor_user_id" not in audit_columns:
        await conn.execute(text(
            "ALTER TABLE factory_audit_events ADD COLUMN actor_user_id INTEGER "
            "REFERENCES factory_users (id) ON DELETE SET NULL"
        ))
    if audit_columns and "actor_credential" not in audit_columns:
        await conn.execute(text("ALTER TABLE factory_audit_events ADD COLUMN actor_credential VARCHAR"))
    if audit_columns:
        from app.services.factory_audit_service import install_forward_coverage

        await install_forward_coverage(conn)
    user_columns = await _sqlite_columns(conn, "factory_users")
    if user_columns:
        if "github_user_id" not in user_columns:
            await conn.execute(text("ALTER TABLE factory_users ADD COLUMN github_user_id BIGINT"))
            user_columns.add("github_user_id")
        if "github_avatar_url" not in user_columns:
            await conn.execute(text("ALTER TABLE factory_users ADD COLUMN github_avatar_url VARCHAR"))
            user_columns.add("github_avatar_url")
        await _sqlite_migrate_factory_users(conn, user_columns)
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uix_factory_users_github_user_id ON factory_users (github_user_id)"
        ))
    await _sqlite_migrate_user_session_clients(conn)
    # After the rebuild above, which copies the rows by column position.
    session_columns = await _sqlite_columns(conn, "user_sessions")
    if session_columns and "sign_in_method" not in session_columns:
        await conn.execute(text("ALTER TABLE user_sessions ADD COLUMN sign_in_method VARCHAR NOT NULL DEFAULT 'github'"))
    if session_columns and "remembered" not in session_columns:
        await conn.execute(text("ALTER TABLE user_sessions ADD COLUMN remembered BOOLEAN NOT NULL DEFAULT 0"))
    for table in ("user_sessions", "signin_attempts"):
        columns = await _sqlite_columns(conn, table)
        if columns and "supervisor_control" not in columns:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN supervisor_control BOOLEAN NOT NULL DEFAULT 0"))
    await _sqlite_migrate_wait_repositories(conn)
    await _sqlite_migrate_snapshot_versions(conn)
    finding_columns = await _sqlite_columns(conn, "campaign_design_findings")
    if finding_columns and "publication_destination" not in finding_columns:
        await conn.execute(text("ALTER TABLE campaign_design_findings ADD COLUMN publication_destination JSON"))
    check_columns = await _sqlite_columns(conn, "github_check_run_history")
    if check_columns and "workflow_run_id" not in check_columns:
        await conn.execute(text("ALTER TABLE github_check_run_history ADD COLUMN workflow_run_id BIGINT"))
    await _sqlite_migrate_hot_lookup_indexes(conn)
    if user_columns and {"id", "created_at"} <= external_actor_columns:
        from app.services.team_directors_service import reconcile_browser_actors_on_upgrade

        await reconcile_browser_actors_on_upgrade(conn)
    if preset_columns:
        from app.services.user_bootstrap import ensure_bootstrap_admin

        await ensure_bootstrap_admin(conn)
    if user_columns and preset_columns and external_actor_columns and await _sqlite_columns(conn, "team_directors"):
        from app.services.supervisor_ownership import assign_owners_on_upgrade

        await assign_owners_on_upgrade(conn)
    await conn.commit()


async def init_db() -> None:
    """Initialize database tables."""
    # Register the derived observation table for CLI and HTTP startup alike.
    from app.models import database, github_work_progress  # noqa: F401
    from app.services.campaign_upgrade_service import install as install_campaign_upgrade
    from app.services.factory_audit_service import install_slot_change_coverage
    from app.services.github_check_history_service import install_check_history_coverage
    from app.services.github_merge_attempt_service import install_merge_attempt_coverage
    from app.services.github_rate_limit_history import install_rate_limit_history_coverage
    from app.services.instance_identity import install_factory_instance
    from app.services.supervisor_ownership import assign_owners_on_upgrade
    from app.services.user_bootstrap import ensure_bootstrap_admin
    from app.upgrade_references import reference_startup, complete_reference_upgrade

    with reference_startup(settings.database_url, test_instance=settings.test_instance) as phase:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)
            await _add_host_level_start_ids(conn)
            await _add_host_gap_start_proven(conn)
            if conn.dialect.name == "postgresql":
                await conn.execute(text(
                    "ALTER TABLE maintainer_messages ADD COLUMN IF NOT EXISTS urgent BOOLEAN DEFAULT FALSE NOT NULL, "
                    "ADD COLUMN IF NOT EXISTS rate_limited_until TIMESTAMP"
                ))
                await conn.execute(text(
                    "ALTER TABLE bridge_session_attachments ADD COLUMN IF NOT EXISTS supervisor_session_id "
                    "INTEGER REFERENCES supervisor_sessions (id)"
                ))
                await conn.execute(text(_SUPERVISOR_ATTACHMENT_INDEX))
                await conn.execute(text(
                    "ALTER TABLE mail_wake_attempts ADD COLUMN IF NOT EXISTS resubmitted_at TIMESTAMP"
                ))
                await conn.execute(text(
                    "ALTER TABLE supervisor_sessions ADD COLUMN IF NOT EXISTS chat_revision INTEGER"
                ))
                await conn.execute(text(
                    "ALTER TABLE supervisor_sessions ADD COLUMN IF NOT EXISTS permission_mode VARCHAR"
                ))
                await conn.execute(text(
                    "ALTER TABLE supervisor_sessions ADD COLUMN IF NOT EXISTS stopped_by_admin_id "
                    "INTEGER REFERENCES factory_users (id)"
                ))
                await conn.execute(text(
                    "ALTER TABLE conversation_messages ADD COLUMN IF NOT EXISTS thread_id VARCHAR"
                ))
                await conn.execute(text(
                    "ALTER TABLE team_github_scopes ADD COLUMN IF NOT EXISTS other_ready_labels JSON DEFAULT '[]'"
                ))
                await conn.execute(text(
                    "ALTER TABLE github_work_items ADD COLUMN IF NOT EXISTS recovery_escalated_at TIMESTAMP"
                ))
                await conn.execute(text(
                    "ALTER TABLE team_github_scopes ADD COLUMN IF NOT EXISTS max_review_rounds INTEGER"
                ))
                await conn.execute(text(
                    "ALTER TABLE github_work_items ADD COLUMN IF NOT EXISTS review_round_state JSON"
                ))
                await conn.execute(text(
                    "ALTER TABLE github_work_items ADD COLUMN IF NOT EXISTS first_brief_at TIMESTAMP, "
                    "ADD COLUMN IF NOT EXISTS unstarted_attempt INTEGER, "
                    "ADD COLUMN IF NOT EXISTS dependency_hold JSON, "
                    "ADD COLUMN IF NOT EXISTS dependency_checked_at TIMESTAMP"
                ))
                await conn.execute(text(
                    "ALTER TABLE github_head_reviews ADD COLUMN IF NOT EXISTS review_kind VARCHAR DEFAULT 'general' NOT NULL"
                ))
                await conn.execute(text(
                    "ALTER TABLE github_attempt_scope_revisions "
                    "ADD COLUMN IF NOT EXISTS previous_initial_ack_at TIMESTAMP, "
                    "ADD COLUMN IF NOT EXISTS initial_ack_restored BOOLEAN"
                ))
                await _repair_open_findings_index(conn)
                await _repair_pending_approval_index(conn)
                client_constraint = await conn.scalar(text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'user_sessions'::regclass AND conname = 'ck_user_sessions_client'"
                ))
                if client_constraint is None or "'mobile'" not in client_constraint:
                    await conn.execute(text(
                        "ALTER TABLE user_sessions DROP CONSTRAINT IF EXISTS ck_user_sessions_client, "
                        f"ADD CONSTRAINT ck_user_sessions_client CHECK ({database.USER_SESSION_CLIENT_CHECK})"
                    ))
                await conn.execute(text(
                    "ALTER TABLE user_sessions "
                    "ADD COLUMN IF NOT EXISTS sign_in_method VARCHAR NOT NULL DEFAULT 'github', "
                    "ADD COLUMN IF NOT EXISTS remembered BOOLEAN NOT NULL DEFAULT FALSE, "
                    "ADD COLUMN IF NOT EXISTS supervisor_control BOOLEAN NOT NULL DEFAULT FALSE"
                ))
                await conn.execute(text(
                    "ALTER TABLE signin_attempts "
                    "ADD COLUMN IF NOT EXISTS supervisor_control BOOLEAN NOT NULL DEFAULT FALSE"
                ))
                await conn.execute(text(
                    "ALTER TABLE mail_external_actors ADD COLUMN IF NOT EXISTS "
                    "was_bound_as_supervisor BOOLEAN DEFAULT FALSE NOT NULL"
                ))
                await conn.execute(text(
                    "ALTER TABLE mail_external_actors ADD COLUMN IF NOT EXISTS "
                    "browser_user_id INTEGER REFERENCES factory_users(id) ON DELETE SET NULL"
                ))
                await conn.execute(text(
                    "ALTER TABLE mail_external_actors ADD COLUMN IF NOT EXISTS browser_admission INTEGER, "
                    "ADD COLUMN IF NOT EXISTS browser_session_id INTEGER"
                ))
                await conn.execute(text(
                    "ALTER TABLE factory_users ADD COLUMN IF NOT EXISTS browser_actor_admission INTEGER NOT NULL DEFAULT 0"
                ))
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_mail_external_actors_token_hash ON mail_external_actors (token_hash)"
                ))
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_mail_external_actors_browser_pool ON mail_external_actors "
                    "(browser_user_id, browser_admission, revoked_at, created_at, id)"
                ))
                await conn.execute(text(
                    "ALTER TABLE mail_external_actors ADD COLUMN IF NOT EXISTS "
                    "owner_user_id INTEGER REFERENCES factory_users(id) ON DELETE SET NULL"
                ))
                await conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_mail_external_actors_owner_user_id "
                    "ON mail_external_actors (owner_user_id)"
                ))
                await _backfill_supervisor_mail_actor_provenance(conn)
                await conn.execute(text(
                    "ALTER TABLE github_work_items ADD COLUMN IF NOT EXISTS attention_disposition JSON"))
                await conn.execute(text(
                    "ALTER TABLE campaign_design_findings ADD COLUMN IF NOT EXISTS publication_destination JSON"))
                await conn.execute(text(
                    "ALTER TABLE github_check_run_history ADD COLUMN IF NOT EXISTS workflow_run_id BIGINT"))
                await conn.execute(text(
                    "ALTER TABLE agent_team_presets ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER "
                    "REFERENCES factory_users (id) ON DELETE SET NULL"
                ))
                await conn.execute(text(
                    "ALTER TABLE agent_team_presets ADD COLUMN IF NOT EXISTS supervisor_binding_source VARCHAR"
                ))
                await conn.execute(text(
                    "ALTER TABLE agent_team_presets ADD COLUMN IF NOT EXISTS "
                    "supervisor_checkin_via VARCHAR DEFAULT 'token' NOT NULL"
                ))
                await _backfill_supervisor_binding_source(conn)
                await conn.execute(text(
                    "ALTER TABLE factory_audit_events ADD COLUMN IF NOT EXISTS actor_user_id INTEGER "
                    "REFERENCES factory_users (id) ON DELETE SET NULL"
                ))
                await conn.execute(text(
                    "ALTER TABLE factory_audit_events ADD COLUMN IF NOT EXISTS actor_credential VARCHAR"
                ))
                await conn.execute(text(
                    "ALTER TABLE factory_users ADD COLUMN IF NOT EXISTS github_user_id BIGINT, "
                    "ADD COLUMN IF NOT EXISTS github_avatar_url VARCHAR, "
                    "ADD COLUMN IF NOT EXISTS last_signed_in_at TIMESTAMP"
                ))
                await _require_distinct_active_github_logins(conn)
                await conn.execute(text(
                    "ALTER TABLE factory_users DROP CONSTRAINT IF EXISTS factory_users_github_login_key"
                ))
                await conn.execute(text(_ACTIVE_GITHUB_LOGIN_INDEX))
                await conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uix_factory_users_github_user_id ON factory_users (github_user_id)"
                ))
                from app.services.team_directors_service import reconcile_browser_actors_on_upgrade

                await reconcile_browser_actors_on_upgrade(conn)
                await ensure_bootstrap_admin(conn)
                await assign_owners_on_upgrade(conn)
            await install_check_history_coverage(conn)
            await install_merge_attempt_coverage(conn)
            await install_rate_limit_history_coverage(conn)
        if settings.database_url.startswith("sqlite"):
            async with engine.connect() as conn:
                await _run_sqlite_compat_migrations(conn)
        async with engine.begin() as conn:
            await install_slot_change_coverage(conn)
        complete_reference_upgrade(phase.database, phase.records, home=phase.home, ops=phase.ops)
        # Every start, not once: v4.6.1 may have worked on this database after a downgrade (#2695).
        from app.services.start_evidence import record_existing_starts

        async with AsyncSession(engine) as db, db.begin():
            await record_existing_starts(db)
        if settings.database_url.startswith("sqlite"):
            from app.services.github_terminal_revision_service import supersede_stale_revisions_at_upgrade

            async with AsyncSession(engine) as db, db.begin():
                await supersede_stale_revisions_at_upgrade(db)
        # #1243: once, at the first start of this version, the teams that get a campaign on upgrade.
        from app.services import host_settings

        async with AsyncSession(engine, expire_on_commit=False) as db:
            await install_campaign_upgrade(db)
            await host_settings.load(db)
