"""List what v4.7 will hold before an upgrade, or what is left to do before going back to v4.6.1.

It only reads, here and on GitHub. Only ``before-downgrade --withdraw`` writes: it withdraws unstarted items.

Importing ``app.database`` can move or lock files, and the services import it. So the settings,
the credential and the files are checked first. Then ``app.database`` is imported without its file preparation.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.cli.doctor import _Parser, _read_only_engine

RESULTS = {0: "COMPLETE: nothing would be held.", 1: "COMPLETE: some issues would be held.",
           2: "INCOMPLETE: this is not the whole answer."}
_LEFT = {0: "COMPLETE: nothing is left to do. Keep dispatch paused, and stop the controller now.",
         1: "COMPLETE: these are left to do before going back.",
         2: "NOT SAFE: this is not the whole answer, or dispatch is not paused."}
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


def _found(file: Path) -> bool:
    """Only "not found" means that a file is not there. Any other failure ends the check."""
    try:
        os.stat(file)
    except FileNotFoundError:
        return False
    return True


def _database(settings, *, write: bool = False) -> str | URL:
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
    if file is None or not _found(file):
        raise _Refused(f"The factory's database was not found. {_SAME_FILES}")
    if write and file.stat().st_uid != os.geteuid():  # the files that a write makes would be closed to the controller
        raise _Refused(f"The factory's database belongs to another user. {_SAME_FILES}")
    wal, shm = (_found(Path(f"{file}{suffix}")) for suffix in ("-wal", "-shm"))
    if wal and not shm:
        raise _Refused("The factory's database was not closed cleanly. Start the factory, then run this again.")
    # Even a read-only open of an idle WAL database creates both files and leaves them.
    return URL.create("sqlite+aiosqlite", database=str(file), query={} if wal else {"immutable": "1"})


def _team_state(scope_id: int | None = None):
    """Of each repository, or of one: is it on, is its dispatch paused, and what decides which issues belong to it."""
    from sqlalchemy import and_, select

    from app.models.database import AgentTeamPreset, TeamGithubScope

    rows = select(TeamGithubScope.id, and_(TeamGithubScope.enabled, AgentTeamPreset.autonomy_enabled).label("on"),
                  AgentTeamPreset.dispatch_paused, TeamGithubScope.preset_id, TeamGithubScope.repo_owner,
                  TeamGithubScope.repo_name, TeamGithubScope.dispatch_label, TeamGithubScope.base_ref,
                  TeamGithubScope.github_auth_mode, TeamGithubScope.github_app_installation_id,
                  AgentTeamPreset.backlog_milestone).join(AgentTeamPreset, AgentTeamPreset.id == TeamGithubScope.preset_id)
    return rows if scope_id is None else rows.where(TeamGithubScope.id == scope_id)


async def _facts(settings) -> dict[str, object]:
    """Every database fact that the way back rests on, as plain values, read through a new open of the database.

    Equal readings: nothing changed in between. A test compares this list with the columns that the check reads.
    """
    from sqlalchemy import select

    from app.models.database import FactoryAuditEvent, GithubApprovalRequest, GithubWorkItem, GithubWorkspace
    from app.services.delivery_records import _current_index
    from app.services.github_work_item_disposition_service import deferral_facts
    from app.services.repository_identity import known_names
    from app.services.start_evidence import classify_start, read_start_evidence

    item, workspace, approval, moved = GithubWorkItem, GithubWorkspace, GithubApprovalRequest, FactoryAuditEvent
    engine = _read_only_engine(_database(settings))
    try:
        async with AsyncSession(engine.execution_options(postgresql_readonly=True)) as db:
            async def rows(query) -> dict[int, tuple]:
                return {row.id: tuple(row) for row in await db.execute(query)}

            return {
                "repositories": {row.id: row for row in await db.execute(_team_state())},
                "items": await rows(select(
                    item.id, item.scope_id, item.issue_number, item.dispatch_status, item.attention_disposition,
                    item.github_updated_at, item.pr_number, item.active_scope_revision, item.retry_requested_at,
                    item.milestone_replaced_at, item.dispatch_nonce, item.dispatch_head_ref, item.dispatch_base_ref)),
                # With the Mail, the launches, the contacts and the pull requests that speak for a start.
                "starts": {row.id: classify_start(row, found) for row, found in await read_start_evidence(db)},
                "workspaces": await rows(select(workspace.id, workspace.leased_item_id)),
                "approvals": await rows(select(approval.id, approval.work_item_id).where(approval.status == "pending")),
                "moves": await rows(select(moved.id, moved.item_id).where(*deferral_facts())),
                "deliveries": {name: value for name, value in vars(await _current_index(db)).items()
                               if name not in ("last", "seen")},  # these two only say how far it was read
                # Without the time of the last look at a name: the factory renews it every hour.
                "names": {name: (row.repository_id, row.conflict) for name, row in (await known_names(db)).items()},
            }
    finally:
        await engine.dispose()


def _scope_rows():
    """Only the columns consumed by this check; never cache incomplete ORM rows."""
    from sqlalchemy import select
    from app.models.database import TeamGithubScope as Scope

    return select(Scope.id, Scope.preset_id, Scope.repo_owner, Scope.repo_name, Scope.enabled,
                  Scope.github_auth_mode, Scope.github_app_installation_id, Scope.base_ref, Scope.dispatch_label)


async def _withdraw(db, client, scope_id: int) -> None:
    """Withdraw as the poll does it, but never for a team that dispatches, or by settings that changed."""
    from app.models.database import TeamGithubScope
    from app.services.github_coordination_service import hold_code
    from app.services.github_withdrawal_service import withdraw_absent
    from app.services.ready_list_service import absent_rows, read_ready_list

    start = (await db.execute(_team_state(scope_id))).one()  # before the settings that the reading uses

    @event.listens_for(db.sync_session, "before_commit")
    def still_allowed(session):
        # Inside the transaction of each write. PostgreSQL keeps the rows until its end; SQLite has only one writer.
        state = session.execute(_team_state(scope_id).with_for_update(read=True)).one_or_none()
        if state != start or (state.on and not state.dispatch_paused):
            raise _Refused("nothing more was withdrawn: its settings or the state of its team changed meanwhile")

    if hold_code():
        raise _Refused("nothing was withdrawn: an operator hold is on")
    scope = (await db.execute(_scope_rows().where(TeamGithubScope.id == scope_id))).one()
    await db.commit()
    await withdraw_absent(db, scope, await read_ready_list(client, scope, absent=absent_rows(db, scope)))


async def _withdraw_all(database: str | URL, client) -> dict[int, str]:
    """For each repository that is off or paused. It returns the problems; the check then reads everything again."""
    from app.models.base import configure_sqlite_connection
    from app.services.github_client import GithubClient

    if sqlite := isinstance(database, URL):  # only a file that exists
        database = database.set(database=Path(database.database).as_uri(), query={"mode": "rw", "uri": "true"})
    engine, problems = create_async_engine(database, hide_parameters=True), {}
    if sqlite:
        event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    sessions = async_sessionmaker(engine, autoflush=False, expire_on_commit=False)
    client = client or GithubClient()
    try:
        async with sessions() as db:
            states = (await db.execute(_team_state())).all()
        for state in states:
            if state.on and not state.dispatch_paused:
                continue  # the check refuses it
            try:
                async with sessions() as db:
                    await _withdraw(db, client, state.id)
            except Exception as exc:
                problems[state.id] = (str(exc) if isinstance(exc, _Refused)
                                      else f"its items could not be withdrawn ({type(exc).__name__})")
        return problems
    finally:
        await engine.dispose()


async def _check_scope(db, client, scope, settings, back: bool, on: bool) -> dict:
    """One configured repository, read and judged as the first poll of v4.7 will do it.

    ``back``: list what v4.6.1 would do otherwise. Its poll admits the same issues, but it ignores the links.
    """
    import httpx
    from sqlalchemy import exists, func, or_, select, true

    from app.models.database import GithubApprovalRequest, GithubWorkItem, GithubWorkspace, TeamGithubScope
    from app.services.campaign_record_service import milestone_title
    from app.services.dependency_facts import RequestRoom, load_facts, prove, read_target
    from app.services.dependency_projection import Reader, project
    from app.services.dependency_rules import evaluate
    from app.services.github_client import GithubClientResponseError
    from app.services.github_dispatch_service import github_dispatch_service
    from app.services.github_watcher_service import (
        _RECOVERABLE_STATUSES, _blocked_admission_numbers, _load_milestone_deferrals, _parse_gh_ts, _repository_scope,
        matches_milestone_route, milestone_routes)
    from app.services.github_work_item_disposition_service import disposition_kind
    from app.services.issue_links_service import blocker_from, read_links, total_blocked_by
    from app.services.ready_list_service import read_ready_list
    from app.services.start_evidence import classify_start, read_start_evidence
    from app.services.work_item_states import ATTENTION_STATUSES, DONE_STATUSES, FINISHED_STATUSES

    if scope.github_auth_mode == "app" and not (settings.github_app_id and settings.github_app_private_key_path):
        raise _Refused("The GitHub App credential is missing: set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH.")
    owner, repo = scope.repo_owner, scope.repo_name
    repository, problems = f"{owner}/{repo}".lower(), []
    item = GithubWorkItem
    # Named columns: a v4.6 database does not have the new ones.
    current = {row.issue_number: row for row in await db.execute(select(
        item.id, item.issue_number, item.dispatch_status, item.attention_disposition, item.github_updated_at,
        item.pr_number, item.active_scope_revision, item.retry_requested_at,
        or_(item.dispatch_nonce.is_not(None), item.dispatch_head_ref.is_not(None), item.dispatch_base_ref.is_not(None),
            exists().where(GithubWorkspace.leased_item_id == item.id)).label("reserved"),
    ).where(item.scope_id == scope.id, item.milestone_replaced_at.is_(None)))}
    # Read after the items, for each repository. So an item without an entry has a recorded start; it is not a new one.
    evidence = await read_start_evidence(db)
    started = {row.id: classify_start(row, found) for row, found in evidence}
    # The first start of v4.7 escalates these, so no poll evaluates them.
    uncertain = {row.id for row, _ in evidence if started[row.id] == "uncertain"
                 and row.dispatch_status == "pending" and row.dispatch_nonce is not None}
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
    if back:
        # Only a merge lasts. v4.6.1 can end the item of another team or free its workspace, and then admits the issue.
        admitted -= set(await db.scalars(select(item.issue_number).join(TeamGithubScope).where(
            *_repository_scope(scope), item.dispatch_status == "merged")))
    else:
        admitted -= await _blocked_admission_numbers(db, scope, admitted)
    admitted = {number for number in admitted
                if matches_milestone_route(routes, scope.preset_id, milestone_title(ready.listed[number]))}
    # The poll also makes a requested retry waiting when its workspace is free, whatever its issue says. On the way
    # back it counts before that: v4.6.1 can free the workspace.
    requested = set(ready.listed) & set(await db.scalars(select(item.issue_number)
        .outerjoin(GithubWorkspace, GithubWorkspace.leased_item_id == item.id)
        .where(item.scope_id == scope.id, item.milestone_replaced_at.is_(None),
               true() if back else GithubWorkspace.id.is_(None),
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
    # An unstarted item that the poll has not withdrawn yet. It defers an item of another milestone, as v4.6.1 does.
    absent_now = {number for number in pending - begun if (issue := ready.confirmed.get(number)) and (
        issue["state"] == "closed" or not own or milestone_title(issue) == own)}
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
    if back:
        done = set(await db.scalars(select(item.issue_number).join(TeamGithubScope).where(
            func.lower(TeamGithubScope.repo_owner) == owner.lower(), func.lower(TeamGithubScope.repo_name) == repo.lower(),
            item.milestone_replaced_at.is_(None), item.dispatch_status.in_(DONE_STATUSES))))  # the rule of v4.6.1
        left = {}
        withdrawal = "the next poll withdraws its item" if on else "run this command with --withdraw"
        for entry in held:
            number = entry["issue"]
            if not (entry["waiting_now"] and number in begun):
                then = f" Then {withdrawal}." if number in pending else ""
                left[number] = ("held", entry["text"], f"Take its ready label off.{then}")
            elif marks[number]["dependency_issue_number"] in done:
                left[number] = ("mark", f"{entry['text']}, by an old mark that v4.6.1 takes for done",
                                "Clear the mark only if the work can start safely, or bring the merge into the branch. "
                                "Otherwise keep dispatch paused after going back.")
        for number in absent_now:
            left[number] = ("withdraw", "Its item still waits, but the issue is closed or not ready any more",
                            f"{withdrawal[0].upper()}{withdrawal[1:]}.")
        for number in pending - begun:
            if current[number].reserved:
                left[number] = ("prepared", "Its start is prepared, but no builder received the work",
                                f"Take its ready label off. Then {withdrawal}.")
        for number, row in current.items():
            if row.dispatch_status not in ("pending", *ATTENTION_STATUSES, *FINISHED_STATUSES) or row.id in uncertain:
                left[number] = ("under_way", "Work is under way, or a start has no result yet",
                                "Let it finish, or stop it.")
        return {"problems": problems, "left": [
            {"issue": number, "kind": kind, "text": text, "step": step}
            for number, (kind, text, step) in sorted(left.items())]}
    return {"problems": problems, "held": held, "uncertain": escalating, "waiting_marks": [
        {"issue": number, "waits_for": mark["dependency_issue_number"],
         "stopped": number not in pending} for number, mark in marks.items()]}


async def _run(client, settings, back: bool, failed: dict[int, str]) -> list[dict]:
    from app.models.database import TeamGithubScope
    from app.services.github_client import GithubClient

    client = client or GithubClient()
    # Before the check chooses how it opens the database: what it reads then lies between the two readings.
    facts = await _facts(settings) if back else {}
    engine = _read_only_engine(_database(settings))
    sessions = async_sessionmaker(engine.execution_options(postgresql_readonly=True),
                                  autoflush=False, expire_on_commit=False)
    try:
        async with sessions() as db:
            # Every one, also switched off: it may be switched on later.
            scopes = (await db.execute(_scope_rows().order_by(TeamGithubScope.id))).all()
        entries = []
        for scope in scopes:
            entry = {"repository": f"{scope.repo_owner}/{scope.repo_name}", "scope_id": scope.id,
                     "team_id": scope.preset_id, "enabled": scope.enabled}
            state = facts["repositories"].get(scope.id) if back else None
            if state:
                entry["on"] = state.on
            try:
                async with sessions() as db:
                    entry |= await _check_scope(db, client, scope, settings, back, bool(state and state.on))
            except Exception as exc:
                # One repository that fails does not hide the others.
                reason = str(exc) if isinstance(exc, _Refused) else f"it could not be read ({type(exc).__name__})"
                entry |= {"problems": [reason]} | (
                    {"left": []} if back else {"held": [], "uncertain": [], "waiting_marks": []})
            entry["problems"] += [failed[scope.id]] if scope.id in failed else []
            if state and state.on and not state.dispatch_paused:
                entry["problems"].append("its team is on, and dispatch is not paused. Pause it first")
            entries.append(entry)
        if back:
            try:
                same = await _facts(settings) == facts
            except Exception:
                same = False
            if not same:
                raise _Refused("Something changed while the check ran, or the second reading failed. Run it again.")
        return entries
    finally:
        await engine.dispose()


def _print_report(report: dict, code: int, back: bool) -> None:
    print((_LEFT if back else RESULTS)[code])
    if "error" in report:
        print(report["error"])
        return
    for entry in report["repositories"]:
        off = "" if entry.get("on", entry["enabled"]) else ", switched off"
        print(f"\n{entry['repository']} (team {entry['team_id']}{off})")
        for problem in entry["problems"]:
            print(f"  {'NOT SAFE' if back else 'NOT READ'}: {problem}")
        if back:
            for item in entry["left"]:
                print(f"  LEFT #{item['issue']} ({item['kind']}): {item['text']}. {item['step']}")
            if off and entry["left"]:
                print("  Keep it switched off until its list is empty.")
            continue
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
    parser.add_argument("command", choices=["before-upgrade", "before-downgrade"])
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")
    parser.add_argument("--withdraw", action="store_true", help=(
        "Only with before-downgrade: first withdraw the unstarted items whose issue is closed or not ready any more, "
        "in each repository that is off or paused."))
    try:
        args = parser.parse_args(argv)
        back = args.command == "before-downgrade"
        if args.withdraw and not back:
            parser.error("--withdraw needs before-downgrade")
    except SystemExit as exc:
        return int(exc.code)
    try:
        settings = _settings()
        failed = asyncio.run(_withdraw_all(_database(settings, write=True), client)) if args.withdraw else {}
        entries = asyncio.run(_run(client, settings, back, failed))
        found = "left" if back else "held"
        code = 2 if any(e["problems"] for e in entries) else 1 if any(e[found] for e in entries) else 0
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
            _print_report(report, code, back)
        sys.stdout.flush()
    except OSError:
        return 2  # nobody got the whole answer
    return code


if __name__ == "__main__":
    raise SystemExit(main())
