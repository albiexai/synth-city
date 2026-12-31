"""Make a copy of a factory's database safe for the rehearsal of v4.7 (CV-E1a, #3383).

Afterwards the copy starts no work, publishes nothing on GitHub, and accepts no old session, token or chat link. Its
repositories and paths are those of the rehearsal. Without --apply it reports the same and changes nothing.

Run it in the backend folder, with the Python of the backend, as the user who will run the rehearsal:

    venv/bin/python ../scripts/spikes/chat-input/prepare_rehearsal.py --database <copy> --repository <owner/name> \
        --checkout-root <folder>

The copy is an SQLite file that already has the tables of this version. The folder is the checkout of the throwaway
repository. Compare the report with the list in #2766 before the first start of the rehearsal.
Exit code 0: prepared. 1: something was left, so nothing was changed. 2: refused or failed, and nothing was changed.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[3] / "backend"
sys.path.insert(0, str(BACKEND))

from app.cli import sign_in  # noqa: E402
from app.utils.repo_utils import derive_repo_identity  # noqa: E402


@dataclass(frozen=True)
class Rule:
    """The new values of a table, as SQL. No values: its rows are deleted.

    A row still needs the change while ``where`` is true, or else while one of its values is not the new one. The check
    asks the same question again.
    """
    table: str
    sets: dict[str, str] | None = None
    where: str | None = None

    @property
    def condition(self) -> str:
        if self.where is None and self.sets is not None:
            return " OR ".join(f"{column} IS NOT ({value})" for column, value in self.sets.items())
        return self.where or "TRUE"


def _empty(columns: str) -> dict[str, str]:
    return dict.fromkeys(columns.split(), "NULL")


def _once(columns: str) -> dict[str, str]:
    """A time that is set only when it is not set yet."""
    return {column: f"coalesce({column}, :now)" for column in columns.split()}


CHECKOUT = {"repo_id": ":repo_id", "repo_path": ":root", "repo_name": ":folder"}
# A team can have a repository only once, so its other ones get a name that nothing on GitHub has.
SCOPE_NAME = ("CASE WHEN id = (SELECT min(id) FROM team_github_scopes AS first WHERE first.preset_id = "
              "team_github_scopes.preset_id) THEN :name ELSE :name || '-scope-' || id END")
FINISHED = "('merged', 'completed', 'cancelled')"
ENDED_REVISIONS = "('completed', 'cancelled', 'rejected', 'exhausted', 'expired', 'superseded')"

RULES = (
    # 1. No work starts, and nothing is published.
    Rule("agent_team_presets", {"autonomy_enabled": "0", "dispatch_paused": "1", "dispatch_pause_reason": "'Rehearsal'",
                                "github_publish_summaries_enabled": "0"}
         | _empty("parent_issue_url description supervisor_note planned_decisions")),
    # First a name that no other row of the team can have.
    Rule("team_github_scopes", {"repo_name": "'scope-' || id"}, f"repo_name IS NOT ({SCOPE_NAME})"),
    Rule("team_github_scopes", {"enabled": "0", "repo_owner": ":owner", "repo_name": SCOPE_NAME, "repo_path": ":root"}
         | _empty("github_app_installation_id design_review build_dir_template build_command_hint")),
    Rule("github_backlog_coordination", {"enabled": "0", "assessments": "'[]'"}
         | _empty("snapshot snapshot_hash last_assessment_token_hash")),
    Rule("github_issue_closures", {"repo_owner": ":owner", "repo_name": ":name"} | _once("completed_at")),
    Rule("campaign_design_reviews"),  # with their findings, which can become issues
    Rule("github_work_items", {"dispatch_status": "'cancelled'"}
         | _empty("handoff_state handoff_target_slot_id pending_reason escalation_reason"),
         f"dispatch_status NOT IN {FINISHED}"),
    Rule("github_work_items", {"issue_url": "'https://github.com/' || :repository || '/issues/' || issue_number"}
         | _empty("retry_requested_at attention_disposition design_reference dependency_hold initial_paths_readiness "
                  "summary_comment_id summary_publish_claim_at review_round_state")),

    # 2. No old credential works, and no old request is open.
    Rule("user_sessions", _once("revoked_at")),
    Rule("signin_attempts"),
    Rule("supervisor_report_grants"),
    # The actor stays, so that its owner can start a Supervisor again. No digest looks like this.
    Rule("mail_external_actors", {"token_hash": "'ended:' || id", "browser_session_id": "NULL"}),
    Rule("factory_maintainers", _once("ended_at")),
    Rule("maintainer_messages"),
    Rule("mail_agent_sessions", _once("closed_at") | {"wake_enabled": "0", "mailbox_status": "'offline'"}
         | _empty("capability_token_hash cwd tmux_target pane_id pid bound_pane_pid bound_pane_proc_start")),
    Rule("conversation_links", {"removed_at": ":now", "removed_reason": "'rehearsal'"}, "removed_at IS NULL"),
    Rule("conversation_link_codes", {"cancelled_at": ":now"}, "used_at IS NULL AND cancelled_at IS NULL"),
    Rule("conversation_confirmations", {"state": "'cancelled'", "cancelled_at": ":now", "cancel_reason": "'rehearsal'"},
         "state IN ('sending', 'open', 'reserved', 'confirmed')"),
    # A delivery that was cut off: nobody knows how far it came.
    Rule("conversation_messages", {"state": "'may_not_have_arrived'", "state_changed_at": ":now"}, "state = 'delivering'"),
    Rule("conversation_messages", {"state": "'failed'", "state_reason": "'rehearsal'", "state_changed_at": ":now"},
         "state IN ('waiting', 'queued')"),
    Rule("conversation_parts", {"state": "'failed'", "failure_code": "'rehearsal'"}, "state IN ('waiting', 'sending')"),
    Rule("conversation_images", {"state": "'failed'"}, "state = 'waiting'"),
    Rule("mail_messages", {"request_status": "'superseded'"}, "request_status = 'pending'"),
    Rule("github_approval_requests", {"status": "'superseded'", "superseded_at": ":now"}, "status = 'pending'"),
    Rule("github_attempt_scope_revisions",
         {"status": "'cancelled'", "cancelled_at": ":now", "cancellation_reason": "'rehearsal'"},
         f"status NOT IN {ENDED_REVISIONS}"),
    Rule("github_attempt_scope_revisions", _empty("previous_initial_ack_at initial_ack_restored")),
    Rule("github_head_reviews", {"status": "'superseded'", "ended_at": ":now"}, "status = 'active'"),
    Rule("github_revision_reviews", {"status": "'superseded'", "ended_at": ":now"}, "status = 'active'"),
    Rule("github_required_check_watches", None, "completion_kind IS NULL"),
    Rule("github_owner_observation_pauses", {"status": "'ended'"}, "status IN ('waiting', 'paused')"),
    Rule("campaign_pace_requests", {"status": "'closed'"}, "status IN ('due', 'open')"),
    Rule("operations_findings", {"status": "'resolved'", "resolved_at": ":now"}, "status = 'open'"),

    # 3. No recorded session or pane is alive, and nothing is leased.
    Rule("agent_pane_bindings"),
    Rule("mail_pane_lifecycles", _once("retired_at")),
    Rule("supervisor_sessions", {"state": "'stopped'", "end_reason": "'stopped'", "ended_at": ":now"}, "ended_at IS NULL"),
    # Without its checkout and its id, an old conversation cannot be resumed.
    Rule("supervisor_sessions", _empty(
        "checkout_path harness_session_id tmux_session pane_id pane_pid pane_proc_start boot_id verified_at")),
    Rule("supervisor_writer_reservations", {"released_at": ":now", "release_reason": "'session_ended'"},
         "released_at IS NULL"),
    Rule("managed_supervisor_runs", {"state": "'exited'", "ended_at": ":now"}, "ended_at IS NULL"),
    Rule("managed_supervisor_runs", {"specification": "'{}'"} | _empty("pid start_ticks boot_id native_session_id")),
    Rule("agent_team_launches", {"status": "'completed_with_errors'", "completed_at": ":now"}, "status = 'running'"),
    Rule("github_workspaces", {"path": ":root || '/workspace-' || id", "dispatchable": "0", "released_at":
                               "CASE WHEN leased_item_id IS NULL THEN released_at ELSE :now END"}
         | _empty("leased_item_id leased_at lease_token push_token_expires_at leased_owner_pid leased_owner_proc_start "
                  "provision_error")),

    # 4. The other repositories and paths are those of the rehearsal.
    Rule("projects", {"path": ":root || '/project-' || id"}),
    # The instructions of an agent are about the old repository, and its launch options can name an old conversation.
    Rule("agent_team_slots", CHECKOUT | _empty(
        "charter bootstrap_prompt launch_options workspace_trust_status workspace_trust_target")),
    Rule("mail_team_members", CHECKOUT | {
        "charter": "NULL", "display_name": "CASE participant_kind WHEN 'repo' THEN :folder ELSE display_name END"}),
    Rule("agent_team_launch_items", {"repo_path": ":root"} | _empty("tmux_target session_name")),
    Rule("github_check_run_history", {"repository": ":repository"}),
    Rule("github_commit_status_history", {"repository": ":repository"}),
    Rule("github_merge_attempts", {"repository": ":repository"}),
    Rule("github_accepted_source_imports", {"accepted_repository": ":repository"}),
    # Readings of the old repositories, and records of files on the old computer. The factory makes new ones.
    *map(Rule, ("github_repository_names", "github_issue_links", "github_milestone_waits", "campaign_backlog_readings",
                "dependency_display_decisions", "github_team_progress", "github_work_progress_snapshots",
                "github_owner_followups", "session_cache", "usage_cache", "mcp_server_cache", "backups",
                "bridge_session_attachments")),
    # The rehearsal measures its own host and starts with no inherited dispatch controls.
    *map(Rule, ("host_monitoring_readings", "host_monitoring_levels", "host_monitoring_holds",
                "host_monitoring_exceptions", "host_monitoring_gap_teams", "host_monitoring_gaps",
                "host_monitoring_mail_count_watermarks", "host_monitoring_policy")),
)

# These columns say what once happened. They may keep an old repository name or an old path. No other column may.
HISTORY = {
    "agent_team_launch_items": "message error",
    "agent_team_launches": "summary",
    "campaign_design_delivery_acceptances": "reason",
    "campaign_pace_requests": "findings",
    "campaign_snapshots": "payload",
    "conversation_confirmations": "action target",
    "conversation_messages": "body",
    "factory_audit_events": "actor_reference context_snapshot correlation_id operation_id replay_key sanitized_reason "
                            "before_values after_values human_review_evidence",
    "github_approval_requests": "reason",
    "github_attempt_scope_revisions": "summary allowed_paths allowed_actions allowed_commands prohibited_actions "
                                      "tool_fallbacks result_summary evidence cancellation_reason",
    "github_delivery_policy_events": "reason",
    "github_head_reviews": "summary evidence_url cause regression_test",
    "github_owner_observation_pauses": "operator_reason",
    "github_plan_refusals": "split_suggestion",
    "github_required_check_watches": "checks completion_checks",
    "github_revision_reviews": "summary evidence_url settlement_reason cause regression_test",
    "github_work_items": "issue_title status_note effort_extension_reason",
    "installation_acknowledgements": "reason evidence",
    "mail_messages": "subject body_markdown payload delivery_key",
    "operations_findings": "subject detail",
}

# Where the old repositories and the old paths are read, before anything is changed. An address of an issue counts too.
_PAIR = "repo_owner||'/'||repo_name"
REPOSITORIES = {
    "team_github_scopes": _PAIR, "github_issue_closures": _PAIR, "campaign_design_reviews": _PAIR,
    "github_repository_names": "name", "github_issue_links": "repository", "github_milestone_waits": "repository",
    "github_check_run_history": "repository", "github_commit_status_history": "repository",
    "github_merge_attempts": "repository", "github_accepted_source_imports": "accepted_repository",
    "github_work_items": "issue_url", "agent_team_presets": "parent_issue_url",
    "campaign_design_findings": "followup_issue_url"}
PATHS = {
    "team_github_scopes": "repo_path", "agent_team_slots": "repo_path workspace_trust_target",
    "mail_team_members": "repo_path", "agent_team_launch_items": "repo_path", "github_workspaces": "path",
    "projects": "path", "mail_agent_sessions": "cwd", "supervisor_sessions": "checkout_path",
    "backups": "file_path", "usage_cache": "project_path", "session_cache": "project_folder",
    "bridge_session_attachments": "storage_path agent_path"}

# Every table of the application, with a digest of the names of its columns. A test compares them, so that nobody adds
# one without a decision here. The copy must have exactly these, and can have the ledger that an SQLite upgrade makes.
LEDGER = "deck_compat_migrations"
LEDGER_COLUMNS = [("name", "VARCHAR", 0, None, 1, 0), ("applied_at", "DATETIME", 1, None, 0, 0)]
TABLES = dict(entry.split(":") for entry in """
agent_pane_bindings:2a1d42af agent_team_launch_items:2cedfd7a agent_team_launches:b2a64b9b agent_team_presets:1818c168
agent_team_slots:3902274e backups:8b2b8bd8 bridge_session_attachments:da19ed31 campaign_backlog_readings:bcdc5898
campaign_design_delivery_acceptances:a14f6bb0 campaign_design_findings:32bf0753 campaign_design_reviews:92699305
campaign_finish_runs:b4bb642e campaign_pace_requests:61efb8af campaign_snapshots:46541a98
campaign_upgrade_backfill:20f74e55 campaign_upgrade_coverage:7fe4ca1f campaigns:8ea7c071
conversation_confirmations:60a80505 conversation_images:314bbe1f conversation_link_codes:179d17fb conversation_links:0235af26
conversation_messages:813620b2 conversation_parts:f682a7c9
dependency_display_decisions:8673ad0f factory_audit_events:453e120d factory_context_keys:98964c0f
factory_instance:f6a87c4e factory_maintainers:ad60bde4 factory_result_cursors:fcd35727 factory_supervisor_binding:092f6f7b factory_users:e044a5b8
github_accepted_source_imports:7f8b5aa9 github_approval_requests:73926a74 github_attempt_scope_revisions:218729db
github_backlog_coordination:ec202514 github_check_run_history:d6f590db github_check_run_history_coverage:7fe4ca1f
github_commit_status_history:762572a3 github_delivery_policy_events:cce1c8d9 github_head_reviews:1d8fb3f5
github_issue_closures:459b522a github_issue_links:fa99080f github_maintenance_events:24c656fa
github_merge_attempt_coverage:7fe4ca1f github_merge_attempts:02ece83a github_milestone_waits:ba988ce9
github_owner_followups:c575493c github_owner_observation_pauses:db4c09c3 github_plan_refusals:26cac1c5
github_rate_limit_history_coverage:7fe4ca1f github_rate_limit_history_gaps:8f2cafc1 github_rate_limit_windows:e9bc0bde
github_repository_names:9196134a github_required_check_recipients:cce689af github_required_check_watches:ef5681b9
github_revision_reviews:e9345029 github_team_progress:f2e382df github_work_items:7531f2f3
github_work_progress_snapshots:1bcd65e8 github_workspaces:46e6b8e7
host_monitoring_exceptions:61d43a62 host_monitoring_gap_teams:adc33f25 host_monitoring_gaps:9059743f
host_monitoring_holds:3545461f host_monitoring_levels:9193dfea host_monitoring_mail_count_watermarks:92ee1f71
host_monitoring_policy:200ce283 host_monitoring_readings:7e2c867b installation_acknowledgements:599c74e9
mail_agent_sessions:84bf99f2 mail_external_actors:4007a76e mail_messages:e09c6006 mail_pane_lifecycles:8fae72c2
maintainer_messages:ff09a3ac mail_receipts:0052b2c8 mail_team_members:87cf42c4 mail_wake_attempts:655a71ce managed_supervisor_runs:1d38442c
marketplaces:832724d7 mcp_server_cache:18e4cf3b operations_findings:9a75c335 projects:d308ad0a session_cache:24689f36
signin_attempts:de2eb1e3 slot_change_coverage:7fe4ca1f supervisor_report_grants:bd236dad
supervisor_run_events:55f24e65 supervisor_sessions:211a25c3 supervisor_writer_reservations:d5eaabd1
team_directors:b7513dcf team_github_scopes:67f0b87a upgrade_reference_stamps:46310c8e usage_cache:88ddc10c
user_sessions:902d4f31
""".split())


class _Refused(Exception):
    """The message is shown as it is, so it never holds a value of the database or of an option."""


def _digest(columns: Iterable[str]) -> str:
    return sha256(" ".join(sorted(columns)).encode()).hexdigest()[:8]


def _identity(file: Path | int) -> tuple[int, int]:
    found = os.stat(file)
    return found.st_dev, found.st_ino


def _configured_files() -> set[tuple[int, int]]:
    """The files that the controller of this installation can open. Links to them have the same identity."""
    from app import upgrade_bootstrap as upgrade

    if Path.cwd().resolve() != BACKEND:  # its settings and a relative address depend on the folder
        raise _Refused("Run this command in the backend folder.")
    try:
        _, configured = upgrade._database_choice(sign_in._settings().database_url, BACKEND)
        entry = upgrade._bindings(Path.home().resolve() / upgrade.NEW_HOME / upgrade.BINDING_NAME)["resources"].get("database")
    except (OSError, RuntimeError, sign_in._Refused):
        raise _Refused("The configured database of this installation cannot be found out.") from None
    files = [configured] if configured else []
    files += [Path(entry[name]) for name in ("old_path", "new_path")] if entry else []
    return {_identity(file) for file in files if file.exists()}


def _check_file(file: Path) -> tuple[int, int]:
    if not file.is_file():
        raise _Refused("The database was not found, or it is not a file.")
    found = _identity(file)
    if found in _configured_files():
        raise _Refused("This is the configured database of this installation. Name a copy of a database.")
    return found


def _open(file: Path, wanted: tuple[int, int]) -> sqlite3.Connection:
    """The one connection, in a transaction that keeps everybody else out, on the file that was checked."""
    db = sqlite3.connect(f"{file.as_uri()}?mode=rw", uri=True, timeout=1, isolation_level=None)
    try:
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN EXCLUSIVE")
        # The one file descriptor that is gone is that of the listing itself.
        opened = {_identity(int(name)) for name in os.listdir("/dev/fd") if os.path.exists(f"/dev/fd/{name}")}
        # The name can get another file between the check and the open.
        if _check_file(file) != wanted or wanted not in opened:
            raise _Refused("The database became another file.")
    except BaseException as error:
        db.close()
        if not isinstance(error, sqlite3.Error):
            raise
        raise _Refused(f"The database cannot be opened alone ({type(error).__name__}). Stop the controller, and "
                       "everything else that uses it.") from None
    return db


def _columns(db: sqlite3.Connection) -> dict[str, list[str]]:
    names = [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                    "AND lower(substr(name, 1, 7)) <> 'sqlite_'")]  # SQLite reserves this beginning
    return {name: [row[1] for row in db.execute(f'PRAGMA table_xinfo("{name}")')] for name in names}


def _check_schema(db: sqlite3.Connection) -> None:
    found = {name: _digest(columns) for name, columns in _columns(db).items()}
    if [row[1:] for row in db.execute(f"PRAGMA table_xinfo({LEDGER})")] == LEDGER_COLUMNS:
        del found[LEDGER]
    if other := sorted(name for name in found.keys() | TABLES.keys() if found.get(name) != TABLES.get(name)):
        raise _Refused(f"The tables are not those of this version: {', '.join(other)}.")


def _old_values(db: sqlite3.Connection, repository: str, root: str) -> re.Pattern[str]:
    """What must not be left: an old repository name or path as a whole, also inside a text or in JSON."""
    def read(places: dict[str, str], keys: str) -> set[str]:
        queries = [f"SELECT {column} FROM {table}" for table, columns in places.items() for column in columns.split()]
        # The same in JSON, in every column that is not history.
        queries += [f'SELECT tree.value FROM "{table}" AS t, json_tree(CASE WHEN json_valid(t."{column}") THEN t."{column}" END)'
                    f" AS tree WHERE tree.key IN ({keys})" for table, columns in _columns(db).items()
                    for column in set(columns) - set(HISTORY.get(table, "").split())]
        return {value for query in queries for value, in db.execute(query) if isinstance(value, str)}

    found = {re.match(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)", value)
             for value in read(REPOSITORIES, "'repository', 'repo'")} - {None}
    names = {name[1] for name in found if name[1].lower() != repository.lower()}
    # Every path is under "/". It becomes an empty text here, which never counts as found.
    paths = {path.rstrip("/") for path in read(PATHS, "'checkout', 'checkout_path', 'repo_path', 'cwd', 'path'")
             if path.startswith("/") and not Path(path).is_relative_to(root)}

    def one_of(values: Iterable[str]) -> str:
        spellings = {spelling for value in values for spelling in (value, json.dumps(value)[1:-1])}
        return "|".join(map(re.escape, sorted(spellings, key=len, reverse=True))) or r"(?!)"

    # The new values come first, because an old path can be a part of them.
    return re.compile(rf"(?<![\w.-])(?:(?i:{re.escape(repository)})|{re.escape(root)}"
                      rf"|(?P<old>(?i:{one_of(names)})|{one_of(paths)}))(?![\w-])")


def _change(db: sqlite3.Connection, values: dict[str, str]) -> list[str]:
    """Follow the rules. It returns one line for each that found something."""
    report = []
    for rule in RULES:
        action = f"DELETE FROM {rule.table}" if rule.sets is None else (
            f"UPDATE {rule.table} SET " + ", ".join(f"{column} = {value}" for column, value in rule.sets.items()))
        if count := db.execute(f"{action} WHERE {rule.condition}", values).rowcount:
            report.append(f"{rule.table}: {count} " + ("deleted" if rule.sets is None else f"changed ({', '.join(rule.sets)})"))
    return report


def _leftovers(db: sqlite3.Connection, values: dict[str, str], old: re.Pattern[str]) -> list[str]:
    """Read everything again. It returns the tables and columns where something is left."""
    left = set()
    for rule in RULES:
        if not db.execute(f"SELECT EXISTS (SELECT 1 FROM {rule.table} WHERE {rule.condition})", values).fetchone()[0]:
            continue
        columns = rule.sets or {}
        wrong = [column for column in columns if re.search(rf"\b{column}\b", rule.where)] if rule.where else [
            column for column, value in columns.items() if db.execute(
                f"SELECT EXISTS (SELECT 1 FROM {rule.table} WHERE {column} IS NOT ({value}))", values).fetchone()[0]]
        left |= {f"{rule.table}.{column}" for column in wrong} or {rule.table}
    db.create_function("has_old", 1, lambda text: isinstance(text, str) and any(
        match["old"] for match in old.finditer(text)), deterministic=True)
    for table, columns in _columns(db).items():
        for column in set(columns) - set(HISTORY.get(table, "").split()):
            if db.execute(f'SELECT EXISTS (SELECT 1 FROM "{table}" WHERE has_old("{column}"))').fetchone()[0]:
                left.add(f"{table}.{column}")
    return sorted(left)


def _prepare(options: argparse.Namespace) -> int:
    from app.upgrade_bootstrap import reference_phase_lock

    if not re.fullmatch(r"[\w.-]+/[\w.-]+", options.repository):
        raise _Refused("The repository must be given as owner/name.")
    if not options.checkout_root.is_absolute() or not options.checkout_root.is_dir():
        raise _Refused("The checkout root must be an existing folder with its full path.")
    root, file = str(options.checkout_root.resolve()), options.database.resolve()
    wanted = _check_file(file)
    owner, name = options.repository.split("/")
    values = {"now": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"), "repository": options.repository, "owner": owner,
              "name": name, "root": root, "folder": Path(root).name, "repo_id": derive_repo_identity(root)["repo_id"]}
    with ExitStack() as held:  # until the commit or the rollback is done
        try:
            held.enter_context(reference_phase_lock(f"sqlite:///{file}"))
        except (OSError, RuntimeError) as error:
            raise _Refused(f"The start of a controller cannot be locked ({type(error).__name__}). One is starting now, "
                           "or an upgrade is not finished.") from None
        with closing(_open(file, wanted)) as db:  # to close it without a commit is a rollback
            _check_schema(db)
            old = _old_values(db, options.repository, root)
            report = _change(db, values)
            if left := _leftovers(db, values, old):
                print(*(f"left: {place}" for place in left), "NOT PREPARED: nothing was changed.", sep="\n")
                return 1
            db.execute("COMMIT" if options.apply else "ROLLBACK")
    print(*report or ["Nothing to change."], sep="\n")
    print("DONE: the copy is prepared." if options.apply else "DRY RUN: nothing was changed. Use --apply to change it.")
    return 0


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, required=True, help="the copy, an SQLite file")
    parser.add_argument("--repository", required=True, help="the throwaway repository, as owner/name")
    parser.add_argument("--checkout-root", type=Path, required=True, help="the folder of its checkout")
    parser.add_argument("--apply", action="store_true", help="change the copy; without it, only report")
    options = parser.parse_args(arguments)
    try:
        return _prepare(options)
    except _Refused as refusal:
        print(f"REFUSED: {refusal} Nothing was changed.", file=sys.stderr)
    except Exception as error:  # Only the type. The error of a database can quote a value.
        print(f"FAILED: {type(error).__name__}. Nothing was changed.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
