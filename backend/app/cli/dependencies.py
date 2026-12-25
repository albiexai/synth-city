"""List what v4.7 will hold, before a factory is upgraded to it. It only reads, here and on GitHub.

Importing ``app.database`` can move or lock files, and the services import it. So the settings,
the credential and the files are checked first. Then ``app.database`` is imported without its file preparation.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cli.doctor import _Parser, _read_only_engine

RESULTS = {0: "COMPLETE: nothing would be held.", 1: "COMPLETE: some issues would be held.",
           2: "INCOMPLETE: this is not the whole answer."}
# One run is not one round of the poll: it may ask GitHub more than a round does.
_REQUESTS = 1000
_SAME_FILES = "Run this command as the user of the factory, with its settings and home folder."


class _Refused(Exception):
    """The message is shown as it is, so it never holds a setting's value."""


def _settings():
    try:
        from app.config import settings
    except Exception as exc:
        # The text of a settings error can hold a secret value.
        raise _Refused(f"The factory's settings cannot be read ({type(exc).__name__}). Check backend/.env. "
                       f"{_SAME_FILES}") from None
    if not settings.github_token:
        raise _Refused("The GitHub credential is missing: set GITHUB_TOKEN as the factory has it. A value that only "
                       "the service's environment holds is not seen by this command.")
    return settings


def _database(settings) -> str | URL:
    """The address to open. Nothing here changes a file, and nothing may follow that would."""
    from app import upgrade_bootstrap as upgrade
    from app.cli.sign_in import _sqlite_file

    explicit = "database_url" in settings.model_fields_set
    if upgrade.moves_are_pending(
            settings.database_url, settings.bridge_attachment_dir, test_instance=settings.test_instance,
            database_explicit=explicit, attachment_explicit="bridge_attachment_dir" in settings.model_fields_set):
        raise _Refused(f"This installation would still have to move files of an older one. {_SAME_FILES}")
    # The services import app.database, which takes the upgrade locks and so creates files. Nothing is left to move,
    # so import it here without that preparation.
    prepare = upgrade.prepare_resource_locations
    upgrade.prepare_resource_locations = lambda address, attachments, **_: (address, attachments)
    try:
        importlib.import_module("app.database")
    finally:
        upgrade.prepare_resource_locations = prepare
    url, configured = upgrade._database_choice(settings.database_url, None)
    if url.get_backend_name() != "sqlite":
        return settings.database_url
    file = configured and _sqlite_file(configured, explicit=explicit)
    if file is None or not file.is_file():
        raise _Refused(f"The factory's database was not found. {_SAME_FILES}")
    wal, shm = (Path(f"{file}{suffix}").exists() for suffix in ("-wal", "-shm"))
    if wal and not shm:
        raise _Refused("The factory's database was not closed cleanly. Start the factory, then run this again.")
    # Even a read-only open of an idle WAL database creates both files and leaves them.
    return URL.create("sqlite+aiosqlite", database=str(file), query={} if wal else {"immutable": "1"})


async def _check_scope(db, client, scope, settings, started: dict[int, str], uncertain: set[int]) -> dict:
    """One configured repository, read and judged as the first poll of v4.7 will do it."""
    import httpx
    from sqlalchemy import exists, select

    from app.models.database import GithubApprovalRequest, GithubWorkItem, GithubWorkspace
    from app.services.campaign_record_service import milestone_title
    from app.services.dependency_facts import RequestRoom, load_facts, prove, read_target
    from app.services.dependency_projection import Reader, project
    from app.services.dependency_rules import evaluate
    from app.services.github_client import GithubClientResponseError
    from app.services.github_dispatch_service import github_dispatch_service
    from app.services.github_watcher_service import (
        _RECOVERABLE_STATUSES, _blocked_admission_numbers, _load_milestone_deferrals, _parse_gh_ts,
        matches_milestone_route, milestone_routes)
    from app.services.github_work_item_disposition_service import disposition_kind
    from app.services.issue_links_service import blocker_from, read_links, total_blocked_by
    from app.services.ready_list_service import read_ready_list

    if scope.github_auth_mode == "app" and not (settings.github_app_id and settings.github_app_private_key_path):
        raise _Refused("The GitHub App credential is missing: set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH.")
    owner, repo = scope.repo_owner, scope.repo_name
    repository, problems = f"{owner}/{repo}".lower(), []
    item = GithubWorkItem
    # Named columns: a v4.6 database does not have the new ones.
    current = {row.issue_number: row for row in await db.execute(select(
        item.id, item.issue_number, item.dispatch_status, item.attention_disposition, item.github_updated_at,
        item.pr_number, item.active_scope_revision, item.retry_requested_at,
    ).where(item.scope_id == scope.id, item.milestone_replaced_at.is_(None)))}
    marks = {number: row.attention_disposition for number, row in sorted(current.items())
             if disposition_kind(row.dispatch_status, row.attention_disposition) == "waiting"}
    escalating = sorted(number for number, row in current.items() if row.id in uncertain)
    pending = {number for number, row in current.items() if row.dispatch_status == "pending"} - set(escalating)
    await db.commit()

    async def absent(listed: set[int]) -> set[int]:
        return pending - listed

    ready = await read_ready_list(client, scope, absent=absent)
    routes = await milestone_routes(db, scope)
    # What the poll admits: a new item, or a stopped one that a change of its issue starts again.
    deferrals = await _load_milestone_deferrals(db, scope, ready.listed.keys())
    new, retried = set(), set()
    for number, issue in ready.listed.items():
        row, deferral, updated = current.get(number), deferrals.get(number), _parse_gh_ts(issue["updated_at"])
        if deferral and updated < deferral.latest_updated_at:
            continue  # the list is older than a move to another milestone
        if row is None or (row.dispatch_status == "cancelled" and deferral and deferral.current_item_id == row.id):
            new.add(number)
        elif (row.dispatch_status in _RECOVERABLE_STATUSES and updated > row.github_updated_at
              and await github_dispatch_service.can_auto_retry_from_issue_update(db, row)):
            retried.add(number)
    admitted = new | retried
    admitted -= await _blocked_admission_numbers(db, scope, admitted)
    admitted = {number for number in admitted
                if matches_milestone_route(routes, scope.preset_id, milestone_title(ready.listed[number]))}
    # The poll also makes a requested retry waiting when its workspace is free, whatever its issue says.
    requested = set(ready.listed) & set(await db.scalars(select(item.issue_number)
        .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == item.id)
        .where(item.scope_id == scope.id, item.milestone_replaced_at.is_(None), GithubWorkspace.id.is_(None),
               item.dispatch_status.in_(_RECOVERABLE_STATUSES), item.retry_requested_at.is_not(None),
               item.attention_disposition.is_(None), item.pr_number.is_(None), item.active_scope_revision == 0,
               ~exists(select(GithubApprovalRequest.id).where(GithubApprovalRequest.work_item_id == item.id,
                                                              GithubApprovalRequest.status == "pending")))))
    await db.commit()
    problems += [f"issue #{number} could not be read" for number in sorted(ready.unreadable)]
    begun = {number for number, row in current.items() if started.get(row.id, "started") != "not_started"}
    # The poll withdraws a waiting item whose issue lost the ready label, unless its work has started.
    waiting = {number for number in pending if number in ready.listed or number in begun}
    if own := routes.get(scope.preset_id):  # the poll first defers every item whose issue left the team's milestone
        left = {number for number in waiting | requested if (issue := ready.issue(number))
                and milestone_title(issue) != own
                and _parse_gh_ts(issue["updated_at"]) >= current[number].github_updated_at}
        waiting, requested = waiting - left, requested - left
    judged = sorted(number for number in admitted | requested | waiting
                    if (issue := ready.issue(number)) and issue["state"] == "open")
    links = await read_links(client, owner, repo, {n: total_blocked_by(ready.issue(n)) for n in judged})
    problems += [f"the links of #{number} were not read completely" for number, found in links.items()
                 if found.status != "read" or not found.complete]
    room = RequestRoom(_REQUESTS)
    target = await read_target(db, client, scope, room=room)
    if target.repository_id is None:
        problems.append("GitHub did not say which repository this is")
    if target.head_sha is None:
        problems.append("the branch that work starts from could not be read")

    marked = {}
    for number in sorted({mark["dependency_issue_number"] for mark in marks.values()}):
        try:
            issue = await client.get_issue(owner, repo, number)
            if issue is not None:
                marked[number] = blocker_from(repository, target.repository_id, issue)
        except (httpx.HTTPError, GithubClientResponseError):
            pass
        if number not in marked:
            problems.append(f"the issue #{number} of a waiting mark could not be read")

    blockers = [blocker for found in links.values() for blocker in found.blockers] + list(marked.values())
    proofs = await prove(db, client, scope, blockers, target, room=room, store=False)
    facts = await load_facts(db, blockers, target, proofs)
    if room.ended:
        problems.append(f"the reading of merges stopped early ({room.ended})")
    problems += [f"a merge of {name}#{number} could not be read" for name, number in sorted(proofs.unproven)]

    held = []
    reader = Reader(frozenset(blocker.repository for blocker in blockers))  # the operator sees every repository
    for number in judged:
        # A new item has no history: an older cancelled item of its issue says nothing about it.
        mark = marks.get(number) if number in waiting else None
        evaluation = evaluate(
            (repository, number), target, links[number], mark and marked.get(mark["dependency_issue_number"]), facts,
            started=number in waiting | retried | requested and number in begun,
            observed_at=ready.read_started_at, mark_event_id=mark and mark.get("audit_event_id", 0))
        if info := project(evaluation, reader, held=True):
            held.append({"issue": number, "reason": info.reason, "text": info.text, "waiting_now": number in waiting,
                         "blockers": [{"repository": blocker.repository, "number": blocker.number,
                                       "reason": blocker.reason, "text": blocker.text} for blocker in info.blockers]})
    return {"problems": problems, "held": held, "uncertain": escalating, "waiting_marks": [
        {"issue": number, "waits_for": mark["dependency_issue_number"],
         "stopped": number not in pending} for number, mark in marks.items()]}


async def _run(database: str | URL, client, settings) -> list[dict]:
    from sqlalchemy import select

    from app.models.database import TeamGithubScope
    from app.services.github_client import GithubClient
    from app.services.start_evidence import classify_start, read_start_evidence

    client = client or GithubClient()
    engine = _read_only_engine(database)
    sessions = async_sessionmaker(engine.execution_options(postgresql_readonly=True),
                                  autoflush=False, expire_on_commit=False)
    try:
        async with sessions() as db:
            # Every one, also switched off: it may be switched on later.
            scopes = (await db.scalars(select(TeamGithubScope).order_by(TeamGithubScope.id))).all()
            evidence = await read_start_evidence(db)
        started = {row.id: classify_start(row, found) for row, found in evidence}
        # The first start of v4.7 escalates these, so no poll evaluates them.
        uncertain = {row.id for row, _ in evidence if started[row.id] == "uncertain"
                     and row.dispatch_status == "pending" and row.dispatch_nonce is not None}
        entries = []
        for scope in scopes:
            entry = {"repository": f"{scope.repo_owner}/{scope.repo_name}", "scope_id": scope.id,
                     "team_id": scope.preset_id, "enabled": scope.enabled}
            try:
                async with sessions() as db:
                    entry |= await _check_scope(db, client, scope, settings, started, uncertain)
            except Exception as exc:
                # One repository that fails does not hide the others.
                reason = str(exc) if isinstance(exc, _Refused) else f"it could not be read ({type(exc).__name__})"
                entry |= {"problems": [reason], "held": [], "uncertain": [], "waiting_marks": []}
            entries.append(entry)
        return entries
    finally:
        await engine.dispose()


def _print_report(report: dict, code: int) -> None:
    print(RESULTS[code])
    if "error" in report:
        print(report["error"])
        return
    for entry in report["repositories"]:
        off = "" if entry["enabled"] else ", switched off"
        print(f"\n{entry['repository']} (team {entry['team_id']}{off})")
        for problem in entry["problems"]:
            print(f"  NOT READ: {problem}")
        for item in entry["held"]:
            now = "waiting now" if item["waiting_now"] else "not queued yet"
            print(f"  HELD #{item['issue']} ({item['reason']}, {now}): {item['text']}")
            if len(item["blockers"]) > 1:
                for blocker in item["blockers"]:
                    print(f"      {blocker['text']}")
        for mark in entry["waiting_marks"]:
            meaning = ("the item is stopped, and the mark is only shown" if mark["stopped"] else
                       "from v4.7 the mark holds the item like a link, also when work has started")
            print(f"  MARK #{mark['issue']} waits for #{mark['waits_for']}: {meaning}.")
        for number in entry["uncertain"]:
            print(f"  UNCERTAIN #{number}: nobody can tell whether a builder received it. "
                  "v4.7 escalates it at its first start.")


def main(argv: Sequence[str] | None = None, *, client=None) -> int:
    parser = _Parser(prog="synth-city dependencies", description=__doc__)
    parser.add_argument("command", choices=["before-upgrade"])
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    try:
        settings = _settings()
        entries = asyncio.run(_run(_database(settings), client, settings))
        code = 2 if any(e["problems"] for e in entries) else 1 if any(e["held"] for e in entries) else 0
        report = {"repositories": entries}
    except _Refused as exc:
        report, code = {"error": str(exc)}, 2
    except Exception as exc:
        report, code = {"error": f"The check failed ({type(exc).__name__})."}, 2
    try:
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")
        if args.json:
            print(json.dumps(report | {"exit_code": code}))
        else:
            _print_report(report, code)
        sys.stdout.flush()
    except OSError:
        return 2  # nobody got the whole answer
    return code


if __name__ == "__main__":
    raise SystemExit(main())
