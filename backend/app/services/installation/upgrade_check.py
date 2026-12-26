"""Tell what stands between a v4.6 factory and v4.7. It only reads.

The names, defaults and states below are v4.6.1's and stay as they are. Never import app.config or app.database here:
the first reads v4.7's settings, the second moves files.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import bindparam, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from app.services.public_url import public_https_url
from app.upgrade_bootstrap import OLD_NAME as OLD_DATABASE_NAME
from app.utils.peer_process import process_is_confirmed_dead, read_proc_stat

DEFAULT_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"
TERMINAL_ITEMS = ("merged", "completed", "closed", "cancelled", "withdrawn")
STOPPED_ITEMS = ("escalated", "failed")
ENDED_REVISIONS = ("completed", "cancelled", "rejected", "exhausted", "expired", "superseded")
ACTIVE_SUPERVISORS = ("running", "starting", "stopping", "lost")
BROWSER_TAB_KEYS = ("deck-ui-", "browser-")
GITHUB_SETTINGS = ("github_oauth_client_id", "github_oauth_client_secret", "synth_city_public_url")

QUERIES = {
    "work_items": """SELECT w.issue_number, w.dispatch_status, s.repo_owner, s.repo_name, w.pr_number,
        w.active_scope_revision, w.retry_requested_at, w.attention_disposition,
        EXISTS (SELECT 1 FROM github_workspaces g WHERE g.leased_item_id = w.id) AS holds_workspace,
        EXISTS (SELECT 1 FROM github_attempt_scope_revisions r WHERE r.work_item_id = w.id
                AND r.status NOT IN :ended) AS unended_revision,
        EXISTS (SELECT 1 FROM github_attempt_scope_revisions r WHERE r.work_item_id = w.id
                AND r.dispatch_nonce = w.dispatch_nonce AND r.revision = w.active_scope_revision) AS revision_found,
        EXISTS (SELECT 1 FROM github_approval_requests a WHERE a.work_item_id = w.id
                AND a.status = 'pending') AS pending_approval
        FROM github_work_items w LEFT JOIN team_github_scopes s ON s.id = w.scope_id
        WHERE w.dispatch_status NOT IN :terminal ORDER BY w.id""",
    "new_work": """SELECT p.id AS preset_id, p.name AS team, s.repo_owner, s.repo_name FROM agent_team_presets p
        JOIN team_github_scopes s ON s.preset_id = p.id WHERE p.autonomy_enabled AND s.enabled ORDER BY s.id""",
    "team_agents": """SELECT b.preset_id, p.name AS team, b.pane_pid, b.pane_proc_start FROM agent_pane_bindings b
        LEFT JOIN agent_team_presets p ON p.id = b.preset_id ORDER BY b.id""",
    "supervisors": """SELECT id, preset_id, state FROM supervisor_sessions
        WHERE ended_at IS NULL AND state IN :active ORDER BY id""",
    "outside": """SELECT m.id, m.display_name, m.repo_name, a.pid FROM mail_agent_sessions a
        JOIN mail_team_members m ON m.id = a.member_id
        WHERE a.closed_at IS NULL AND a.team_slot_id IS NULL ORDER BY m.id""",
    "actors": """SELECT id, actor_key, display_name FROM mail_external_actors WHERE revoked_at IS NULL AND id NOT IN
        (SELECT supervisor_actor_id FROM agent_team_presets WHERE supervisor_actor_id IS NOT NULL) ORDER BY id""",
    "users": """SELECT id, github_login, github_user_id FROM factory_users WHERE removed_at IS NULL
        AND (github_login IS NOT NULL OR github_user_id IS NOT NULL) ORDER BY id""",
}
IN_THE_WAY = {
    "work_items": 'Work items are not finished. Let them finish. A page that offers "Abandon work item" (dispatched, '
                  "verifying or waiting for review) can end one. It then counts as stopped, and blocks nothing once it "
                  "holds no workspace and no scope revision.",
    "held_stopped_items": "Stopped work items still hold something. End what each one holds.",
    "new_work": "New work can still start. Switch autonomy off, or disable the repository.",
    "team_agents": "Team agents are still running. Stop them; they must be launched again after the upgrade.",
    "supervisors": "Managed Supervisors are still running. Stop them.",
}


class CannotTell(Exception):
    """The check has no answer. The message never holds a setting's value."""


class V46Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file_encoding="utf-8", case_sensitive=False, extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./synth_city.db"
    github_oauth_client_id: str = ""
    github_oauth_client_secret: str = ""
    operator_token: str = ""
    synth_city_public_url: str = ""
    mail_capability_tokens_required: bool = True


def read_settings(env_file: Path | None) -> V46Settings:
    path = DEFAULT_ENV_FILE if env_file is None else env_file
    try:
        with path.open("rb"):
            pass
    except FileNotFoundError:
        if env_file is not None:
            raise CannotTell("The settings file does not exist.") from None
    except OSError:
        raise CannotTell("The settings file cannot be read.") from None
    try:
        return V46Settings(_env_file=path)
    except ValidationError as exc:
        names = ", ".join(sorted({str(error["loc"][0]).upper() for error in exc.errors(include_input=False)}))
        raise CannotTell(f"v4.6 cannot read the value of {names}.") from None
    except (OSError, ValueError):
        raise CannotTell("The settings file cannot be read.") from None


def database_address(settings: V46Settings, env_file: Path | None, database: Path | None) -> URL:
    """The address to open. A SQLite file that nobody has open is read as it is, so that no file appears beside it."""
    if database is not None:
        url = URL.create("sqlite+aiosqlite", database=str(database))
    else:
        try:
            url = make_url(settings.database_url)
        except (ArgumentError, ValueError):
            raise CannotTell("v4.6 cannot read the value of DATABASE_URL.") from None
    if url.get_backend_name() != "sqlite":
        return url
    # Only a plain address surely names the file that v4.6 opens. Options change how SQLite reads the name.
    unsure = CannotTell("DATABASE_URL does not surely name the file that v4.6 opens. Give the file with --database.")
    name = url.database or ":memory:"
    if url != URL.create(url.drivername, database=name) or name.startswith((":memory:", "file:")):
        raise unsure
    # v4.6 runs in the folder of its .env file, and a relative address starts there.
    folder = Path.cwd() if database is not None else (env_file or DEFAULT_ENV_FILE).absolute().parent
    path = (folder / name).resolve()
    if database is None:
        # v4.6 first expands "~" and follows links. If that gives the old name, it opens the file that it has moved.
        # If not, SQLAlchemy opens the address, and shortens "folder/.." as text before any link is followed.
        opened = Path(os.path.abspath(folder.resolve() / name)).resolve()
        if str(Path(name)).startswith("~") or OLD_DATABASE_NAME in (path.name, opened.name):
            raise unsure
        path = opened
    url = url.set(database=str(path))
    wal, shm, journal = (Path(f"{path}{end}") for end in ("-wal", "-shm", "-journal"))
    if wal.exists() and shm.exists():
        return url
    if any(file.exists() and file.stat().st_size for file in (wal, journal)):
        raise CannotTell("The database has unfinished writes. Start and stop v4.6 once, and check again.")
    return url.update_query_dict({"immutable": "1"})


async def read_factory(connection) -> dict[str, list]:
    if connection.dialect.name != "sqlite":
        await connection.execute(text("SET TRANSACTION READ ONLY"))
    values = {"work_items": {"terminal": TERMINAL_ITEMS, "ended": ENDED_REVISIONS},
              "supervisors": {"active": ACTIVE_SUPERVISORS}}
    rows = {}
    for name, query in QUERIES.items():
        given = values.get(name, {})
        statement = text(query).bindparams(*(bindparam(key, expanding=True) for key in given))
        rows[name] = (await connection.execute(statement, given)).all()
    return rows


def _process(pid: int, start: str) -> str:
    seen = read_proc_stat(pid)
    if (seen is not None and seen[1] != start) or process_is_confirmed_dead(pid):
        return "gone"
    return "unknown" if seen is None else "running"


def _clean(value: object) -> str:
    return "".join(char if char.isprintable() else "?" for char in str(value))


def _entry(code: str, summary: str, items=()) -> dict:
    return {"code": code, "summary": summary, "items": [_clean(item) for item in dict.fromkeys(items)]}


def _retry(item) -> str:
    """What can start a stopped item again. It follows v4.6's rules, and promises no button that they refuse."""
    if item.retry_requested_at is not None:
        return "A requested retry may run when the team resumes, if the item is still eligible."
    clean = item.pr_number is None and not item.active_scope_revision and not item.pending_approval
    if item.dispatch_status == "failed":
        return "It retries after a later update of its issue." if clean else "It does not retry by itself."
    mark = item.attention_disposition
    mark = json.loads(mark) if isinstance(mark, str) else mark  # PostgreSQL gives the value, SQLite its text
    if clean and (mark or {}).get("kind") != "split":
        return 'You can still use "Retry" on its page.'
    return "Its page offers no retry."


def _work_items(rows: list) -> tuple[list[str], list[str], list[str], list[str]]:
    """The items in flight, the stopped ones that hold something, those that hold nothing, and the unreadable ones."""
    flying, held, free, unreadable = [], [], [], []
    for row in rows:
        name = f"{row.repo_owner}/{row.repo_name}#{row.issue_number} ({row.dispatch_status})"
        holds = [what for what, holding in (("a workspace", row.holds_workspace),
                                            ("an unended scope revision", row.unended_revision)) if holding]
        if row.dispatch_status not in STOPPED_ITEMS:
            flying.append(name)
            continue
        missing = row.active_scope_revision and not row.revision_found  # unreadable, whatever else is held
        if missing:
            unreadable.append(f"{name}: scope revision {row.active_scope_revision} is not found")
        if holds:
            release = 'use "Force-release workspace" on its page.'
            if not row.unended_revision:
                action = release[0].upper() + release[1:]
            elif row.holds_workspace:
                action = f"Ask the Leader to end the revision, and {release}"
            else:
                action = "Ask the Leader to end it."
            held.append(f"{name}: holds {' and '.join(holds)}. {action}")
        elif not missing:
            free.append(f"{name}: {_retry(row)}")
    return flying, held, free, unreadable


def _told(settings: V46Settings, rows: dict[str, list], was_on: bool) -> list[dict]:
    unusable = [name.upper() for name in GITHUB_SETTINGS if not getattr(settings, name).strip()]
    address = settings.synth_city_public_url.strip()
    if address and public_https_url(address) is None:
        unusable.append("SYNTH_CITY_PUBLIC_URL")
    people = {user.id: f"user {user.id} ({user.github_login or 'no GitHub name'})" for user in rows["users"]}
    outside = [f"member {row.id} ({row.display_name}), {row.repo_name}" for row in rows["outside"]
               if row.pid is None or not process_is_confirmed_dead(row.pid)]
    actors = [f"actor {row.id} ({row.display_name})" for row in rows["actors"]
              if not row.actor_key.startswith(BROWSER_TAB_KEYS)]
    unchecked = [people[user.id] for user in rows["users"] if user.github_user_id is None]
    told = []
    if outside:
        told.append(_entry("agents_outside_teams", "Agents outside a team lose Agent Mail.", outside))
    if actors:
        told.append(_entry("external_actors", "These external actors are no team's Supervisor. They will not see "
                           "members or send Mail.", actors))
    if sys.platform != "linux":
        told.append(_entry("platform", "Agent teams and Agent Mail need Linux or WSL. They stop on this computer."))
    if not settings.mail_capability_tokens_required:
        told.append(_entry("mail_tokens", "MAIL_CAPABILITY_TOKENS_REQUIRED stops working. Agents always need a token."))
    if unusable and any(getattr(settings, name) for name in GITHUB_SETTINGS):
        now = "It is on now, and people can no longer use it." if was_on else "It stays off."
        told.append(_entry("github_stays_off", f"GitHub sign-in needs these settings, each one usable. {now}", unusable))
    if address and unusable:
        told.append(_entry("public_address", "The factory has a public address. That address will need GitHub sign-in, "
                           "or a tunnel to this computer."))
    if not unusable and not was_on:
        missing = [name.upper() for name in ("operator_token", "mail_capability_tokens_required")
                   if not getattr(settings, name)]
        told.append(_entry("github_turns_on", f"GitHub sign-in will turn on. Only {' and '.join(missing)} kept it off. "
                           "These people can then sign in.", people.values()))
    if unchecked:
        told.append(_entry("unchecked_accounts", "These accounts have a GitHub name and no GitHub id. Whoever holds the "
                           "name on GitHub gets in. Check each one before GitHub sign-in turns on.", unchecked))
    return told


def evaluate(settings: V46Settings, rows: dict[str, list]) -> dict:
    was_on = all(getattr(settings, name) for name in
                 (*GITHUB_SETTINGS, "operator_token", "mail_capability_tokens_required"))
    flying, held, free, unknown = _work_items(rows["work_items"])
    found = {
        "work_items": flying,
        "held_stopped_items": held,
        "new_work": [f"team {row.preset_id} ({row.team}): {row.repo_owner}/{row.repo_name}" for row in rows["new_work"]],
        "team_agents": [],
        "supervisors": [f"session {row.id}, team {row.preset_id} ({row.state})" for row in rows["supervisors"]],
    }
    for row in rows["team_agents"]:
        team = "deleted team" if row.preset_id is None else f"team {row.preset_id} ({row.team})"
        state = _process(row.pane_pid, row.pane_proc_start)
        if state != "gone":
            (unknown if state == "unknown" else found["team_agents"]).append(f"{team}, process {row.pane_pid}")
    working = [_entry(code, IN_THE_WAY[code], items) for code, items in found.items() if items]
    in_environment = {name.lower() for name in os.environ}
    need_not_stop = [entry | {"summary": "Stay as they are after the restart." if entry["code"] == "held_stopped_items"
                              else "Goes on after the restart."} for entry in working] if was_on else []
    if free:
        need_not_stop.append(_entry("stopped_items", "Work items are stopped. They stay stopped after the upgrade.", free))
    return {
        "v46_sign_in": "on" if was_on else "off",
        "in_the_way": [] if was_on else working,
        "need_not_stop": need_not_stop,
        "told": _told(settings, rows, was_on),
        "unknown": [_clean(item) for item in unknown],
        "from_environment": sorted(name.upper() for name in V46Settings.model_fields if name in in_environment),
    }


def exit_code(report: dict) -> int:
    if report["unknown"]:
        return 2
    return 1 if report["in_the_way"] else 0
