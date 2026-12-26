"""`synth-city dependencies before-upgrade` against a database that the real v4.6.1 source made.

GitHub is a fake that has only reading methods.
"""
import asyncio
from datetime import datetime
import errno
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app import upgrade_bootstrap as upgrade
from app.cli import dependencies as cli
from app.config import settings
from app.models.database import AgentTeamPreset, GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.services.github_client import GithubClientResponseError
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - the fixtures of the gated poll
    ISSUES, JANUARY, MARK, READY, host_has_enough_memory, no_discovered_panes, reason, store, team,
)
from tests.upgrade.test_upgrade_check import ITEM, SCOPE, TEAM, row, v461_schema  # noqa: F401 - a fixture
from tests.upgrade.v461_fixture import BACKEND, V461_SOURCE_SHA

OTHER_TEAM = row(TEAM, id=2, name="Beta", autonomy_enabled=1)
OTHER_SCOPE = row(SCOPE, id=2, preset_id=2, repo_name="s", repo_path="/s", enabled=1)


def pending(number, **changes):
    return row(ITEM, **({"id": number, "issue_number": number, "dispatch_status": "pending"} | changes))


class FakeGithub:
    """``issues`` maps "owner/name" to {number: blocker numbers}. An issue in ``ready`` carries the ready label."""

    def __init__(self, issues, *, ready=None, unread=(), failing=(), nameless=(), folder=None):
        self.issues, self.unread, self.failing, self.folder = issues, set(unread), set(failing), folder
        self.nameless = set(nameless)
        self.ready = ready if ready is not None else {name: set(found) for name, found in issues.items()}
        self.files = None

    def _issue(self, repository, number):
        return {
            "number": number, "title": "a title from GitHub", "state": "open", "state_reason": None, "milestone": None,
            "repository_url": f"https://api.github.com/repos/{repository}", "updated_at": "2026-12-01T00:00:00Z",
            "html_url": f"https://github.com/{repository}/issues/{number}",
            "labels": [{"name": "a"}] if number in self.ready.get(repository, ()) else [],
            "issue_dependencies_summary": {"total_blocked_by": len(self.issues[repository][number])},
        }

    async def list_ready_issues(self, owner, repo, label):
        if self.folder:
            self.files = sorted(path.name for path in self.folder.iterdir())
        name = f"{owner}/{repo}"
        if name in self.failing:
            raise GithubClientResponseError("GitHub did not answer")
        return [self._issue(name, number) for number in sorted(self.ready.get(name, ()))]

    async def get_issue(self, owner, repo, number, *, token=None):
        return self._issue(f"{owner}/{repo}", number) if number in self.issues[f"{owner}/{repo}"] else None

    async def read_blocked_by(self, owner, repo, numbers):
        name = f"{owner}/{repo}"
        return {number: None if number in self.unread else {
            "number": number,
            "blockedBy": {
                "totalCount": len(self.issues[name][number]), "pageInfo": {"hasNextPage": False},
                "nodes": [{"number": blocker, "title": "b", "state": "OPEN", "stateReason": None,
                           "repository": {"nameWithOwner": name, "databaseId": 1}}
                          for blocker in self.issues[name][number]],
            },
            "issueDependenciesSummary": {"totalBlockedBy": len(self.issues[name][number])},
        } for number in numbers}

    async def resolve_repository(self, owner, repo, *, token=None, before_request=lambda: None):
        before_request()
        if f"{owner}/{repo}" in self.nameless:
            raise GithubClientResponseError("GitHub did not answer")
        return 1, f"{owner}/{repo}"

    async def get_ref(self, owner, repo, branch, *, token=None):
        return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": "a" * 40}}


@pytest.fixture
def factory(v461_schema, tmp_path, monkeypatch, capsys):  # noqa: F811
    """run(github, *rows) returns the exit code and the JSON report; the printed text is in run.text."""
    database = tmp_path / "synth_city.db"
    database.write_bytes(v461_schema)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setattr(settings, "github_token", "fake-token")

    def run(github, *rows):
        with sqlite3.connect(database) as db:
            for table, values in rows:
                db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                           tuple(values.values()))
        db.close()
        run.hash = hashlib.sha256(database.read_bytes()).hexdigest()
        code = cli.main(["before-upgrade", "--json"], client=github)
        report = json.loads(capsys.readouterr().out)
        assert report["exit_code"] == code
        assert cli.main(["before-upgrade"], client=github) == code
        run.text = capsys.readouterr().out
        return code, report

    run.database = database
    return run


def held(report, repository="o/r"):
    [found] = [entry for entry in report["repositories"] if entry["repository"] == repository]
    return {entry["issue"]: (entry["text"], entry["waiting_now"]) for entry in found["held"]}


def test_runs_on_a_v461_database(factory):
    github = FakeGithub({"o/r": {11: [], 12: [11], 13: [11]}}, ready={"o/r": {12, 13}}, folder=factory.database.parent)
    code, report = factory(github, TEAM, SCOPE, pending(12))
    assert (code, held(report)) == (1, {12: ("Waiting for #11", True), 13: ("Waiting for #11", False)})
    assert "#12" in factory.text and "Waiting for #11" in factory.text and "a title from GitHub" not in factory.text
    # Nothing is written: the same bytes, and no file beside the database, also while it is open.
    assert hashlib.sha256(factory.database.read_bytes()).hexdigest() == factory.hash
    assert github.files == sorted(path.name for path in factory.database.parent.iterdir()) == ["synth_city.db"]


@pytest.mark.parametrize("milestone, expected", [
    (None, {1: "blocked", 4: "blocker_cancelled", 7: "blocked", 9: "blocked"}),
    # The poll defers what left the team's milestone, and does not try it again.
    ("v4.7", {1: "blocked", 9: "blocked"}),
], ids=["any-milestone", "team-milestone"])
@pytest.mark.asyncio
async def test_lists_what_the_first_poll_then_holds(
        team, tmp_path, monkeypatch, capsys, milestone, expected):  # noqa: F811
    """The check first, then the real round of the scheduler with its gate, on the same database and GitHub."""
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path}/names.db")
    monkeypatch.setattr(settings, "github_token", "fake-token")
    github = team.github
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone=milestone)
    github.changes[1] = {"milestone": milestone and {"number": 1, "title": milestone}}
    open_one, cancelled = github.blocker(40), github.blocker(42, "CLOSED", "NOT_PLANNED")
    github.listed = {1: [open_one], 2: [], 3: [github.blocker(41, "CLOSED", "COMPLETED")], 4: [cancelled],
                     5: [open_one], 7: [open_one], 8: [open_one], 9: [open_one]}
    await team.add(4)
    await team.add(5, first_brief_at=JANUARY)  # a new link stops nothing that has started
    if not milestone:  # with one, the watcher asks for an unlisted issue inside a transaction, which this GitHub refuses
        await team.add(6)  # its ready label was removed: the poll withdraws it
        github.answers[f"{ISSUES}/6"] = github.issue(6, 1, labels=())  # one link
    await team.add(7, dispatch_status="escalated")  # its issue changed since, so the poll tries it again
    await team.add(8, dispatch_status="escalated", github_updated_at=datetime(2027, 1, 1))
    github.answers[f"{ISSUES}/8"] = github.issue(8, labels=(READY,))
    # A requested retry that waited for its workspace: the poll makes it waiting whatever its issue says.
    await team.add(9, dispatch_status="escalated", github_updated_at=datetime(2027, 1, 1), retry_requested_at=JANUARY)
    github.answers[f"{ISSUES}/9"] = github.issue(9, labels=(READY,))

    code = await asyncio.to_thread(cli.main, ["before-upgrade", "--json"], client=github.client)
    output = capsys.readouterr().out
    assert code == 1
    listed = {entry["issue"]: entry["reason"] for entry in
              json.loads(output)["repositories"][0]["held"]}
    rows = await team.poll()

    assert listed == {number: reason(row) for number, row in rows.items() if row.dependency_hold}
    assert listed == expected


def test_disabled_team_is_checked(factory):
    github = FakeGithub({"o/r": {11: [], 12: [11]}, "o/s": {21: []}}, ready={"o/r": {12}, "o/s": {21}})
    code, report = factory(github, TEAM, SCOPE, OTHER_TEAM, OTHER_SCOPE)
    assert [(entry["repository"], entry["enabled"]) for entry in report["repositories"]] == [
        ("o/r", False), ("o/s", True)]
    assert (code, held(report), held(report, "o/s")) == (1, {12: ("Waiting for #11", False)}, {})


@pytest.mark.parametrize("fault", [{"unread": [12]}, {"failing": ["o/r"]}, {"nameless": ["o/r"]}],
                         ids=["links", "ready-list", "repository"])
def test_incomplete_links_fail_the_check(factory, fault):
    github = FakeGithub({"o/r": {11: [], 12: [11]}, "o/s": {21: [], 22: [21]}},
                        ready={"o/r": {12}, "o/s": {22}}, **fault)
    code, report = factory(github, TEAM, SCOPE, OTHER_TEAM, OTHER_SCOPE)
    assert code == 2
    assert report["repositories"][0]["problems"] and "INCOMPLETE" in factory.text
    assert held(report, "o/s") == {22: ("Waiting for #21", False)}  # one failed repository does not hide the others


@pytest.mark.parametrize("token, mode, words", [
    ("", "unknown", "GITHUB_TOKEN"), ("fake-token", "app", "GitHub App credential"),
])
def test_missing_credential_fails(factory, monkeypatch, token, mode, words):
    monkeypatch.setattr(settings, "github_token", token)
    monkeypatch.setattr(settings, "github_app_id", "")
    code, report = factory(FakeGithub({"o/r": {}}), TEAM, row(SCOPE, github_auth_mode=mode))
    assert code == 2 and words in json.dumps(report) and words in factory.text


def test_uncertain_items_are_listed(factory):
    github = FakeGithub({"o/r": {9: [], 11: [], 12: [11], 13: []}}, ready={"o/r": {12, 13}})
    mark = json.dumps({"kind": "waiting", "dependency_issue_number": 9, "reason": "later", "audit_event_id": 1})
    # A retry that v4.6.1 had not launched yet: nobody can say whether a builder has the work.
    unsure = {"dispatch_nonce": "n", "dispatch_attempt": 1}
    code, report = factory(github, TEAM, SCOPE, pending(12, attention_disposition=mark, **unsure),
                           pending(13, dispatch_status="escalated", **unsure))
    assert report["repositories"][0]["uncertain"] == [12]
    # v4.7 escalates it at its first start, so no poll holds it, and its mark is that of a stopped item.
    assert (code, held(report)) == (0, {})
    assert report["repositories"][0]["waiting_marks"] == [{"issue": 12, "waits_for": 9, "stopped": True}]
    assert "UNCERTAIN #12" in factory.text


def test_old_waiting_mark_holds_until_done(factory):
    github = FakeGithub({"o/r": {9: [], 11: [], 12: [11], 14: []}}, ready={"o/r": set()})
    mark = json.dumps({"kind": "waiting", "dependency_issue_number": 9, "reason": "later", "audit_event_id": 1})
    # Item 12 has started: the poll keeps it without its ready label, and its new link stops nothing. Its mark holds.
    started = pending(12, attention_disposition=mark, ack_received_at=ITEM[1]["created_at"])
    code, report = factory(github, TEAM, SCOPE, started, pending(14, dispatch_status="escalated", attention_disposition=mark))
    assert (code, held(report)) == (1, {12: ("Waiting for #9", True)})
    marks = report["repositories"][0]["waiting_marks"]
    assert [(entry["issue"], entry["waits_for"], entry["stopped"]) for entry in marks] == [(12, 9, False), (14, 9, True)]
    assert "#14 waits for #9" in factory.text


@pytest.mark.parametrize("ended_at, expected", [
    ("2026-11-01 00:00:00", (1, {12: ("Waiting for #11", False)})),
    ("2026-12-02 00:00:00", (0, {})),  # the list is older than the departure, so the poll admits nothing
], ids=["returned", "stale-list"])
def test_a_deferred_issue_that_returns_is_judged(factory, ended_at, expected):
    """The poll admits it again as a new item, so a link can hold it although a cancelled item exists."""
    github = FakeGithub({"o/r": {11: [], 12: [11]}}, ready={"o/r": {12}})
    departure = ("factory_audit_events", dict(
        id=1, occurred_at=ended_at, recorded_at=ended_at, event_kind="stopped_work_item_ended",
        source="github_end_stopped_item_service.end_stopped_item", record_kind="observed", actor_kind="system",
        item_id=12, action_outcome="applied", after_values=json.dumps({"outcome": "deferred"})))
    code, report = factory(github, TEAM, SCOPE,
                           pending(12, dispatch_status="cancelled", github_updated_at=ended_at), departure)
    assert (code, held(report)) == expected


# The command in a process of its own, which has imported nothing of the application before.
_FRESH = """
import sys
from app.cli import dependencies as cli


class GitHub:
    async def list_ready_issues(self, owner, repo, label):
        return [{"number": 12, "title": "t", "state": "open", "milestone": None, "updated_at": "2026-12-01T00:00:00Z",
                 "repository_url": "https://api.github.com/repos/o/r",
                 "html_url": "https://github.com/o/r/issues/12", "labels": [],
                 "issue_dependencies_summary": {"total_blocked_by": 0}}]

    async def resolve_repository(self, owner, repo, **_):
        return 1, f"{owner}/{repo}"

    async def get_ref(self, owner, repo, branch, **_):
        return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": "a" * 40}}


sys.exit(cli.main(["before-upgrade"], client=GitHub()))
"""


@pytest.mark.parametrize("old_file, code, words", [
    (True, 2, "move files"), (False, 0, "nothing would be held"),
], ids=["move-pending", "success"])
def test_a_fresh_process_changes_no_file(v461_schema, tmp_path, old_file, code, words):  # noqa: F811
    """A current database does not prove that nothing is left to move; the import of the application would move it."""
    database, home = tmp_path / "data" / "synth_city.db", tmp_path / "home"
    database.parent.mkdir()
    database.write_bytes(v461_schema)
    with sqlite3.connect(database) as db:
        for table, values in (TEAM, SCOPE):
            db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                       tuple(values.values()))
    db.close()
    home.mkdir()
    if old_file:
        kept = home / upgrade.OLD_HOME / "backups/keep.zip"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"old")

    def files():
        return {str(path.relative_to(tmp_path)): path.is_file() and path.read_bytes() for path in tmp_path.rglob("*")}

    before = files()
    result = subprocess.run(
        [sys.executable, "-B", "-c", _FRESH], cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={"HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": str(BACKEND),  # git checks the branch name
             "DATABASE_URL": f"sqlite+aiosqlite:///{database}", "GITHUB_TOKEN": "fake-token"})
    assert result.returncode == code, result.stderr[-2000:]
    assert words in result.stdout
    assert files() == before


@pytest.fixture
def back(team, tmp_path, monkeypatch, capsys):  # noqa: F811
    """run(*options) of before-downgrade: the exit code, and what is left as {issue: kind}. The team is paused or off."""
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path}/names.db")
    monkeypatch.setattr(settings, "github_token", "fake-token")

    async def run(*options):
        team.github.db = None
        code = await asyncio.to_thread(cli.main, ["before-downgrade", "--json", *options], client=team.github.client)
        run.report = json.loads(capsys.readouterr().out)
        entry = run.report.get("repositories", [{"problems": [run.report.get("error")], "left": []}])[-1]
        run.problems = entry["problems"]
        return code, {item["issue"]: item["kind"] for item in entry["left"]}

    async def set_state(state):
        await team.change(AgentTeamPreset, team.ids.preset, dispatch_paused=state == "paused",
                          autonomy_enabled=state != "team off", leader_slot_id=None if state == "team off" else team.ids.leader)
        await team.change(TeamGithubScope, team.ids.scope, enabled=state != "repository off")

    async def seen_state():
        async with team.store() as db:
            preset, scope = await db.get(AgentTeamPreset, team.ids.preset), await db.get(TeamGithubScope, team.ids.scope)
            return preset.autonomy_enabled, preset.dispatch_paused, scope.enabled

    run.set_state, run.seen_state = set_state, seen_state
    return run


def label_off(github, number):
    github.listed.pop(number, None)
    github.answers[f"{ISSUES}/{number}"] = github.issue(number, labels=())


@pytest.mark.parametrize("state", ["paused", "repository off"])
@pytest.mark.parametrize("kind", ["held", "prepared", "mark", "under_way", "stopped"])
@pytest.mark.asyncio
async def test_each_leftover_has_its_way_out(team, back, kind, state):  # noqa: F811
    github = team.github
    await back.set_state(state)
    github.listed = {1: [github.blocker(40)] if kind == "held" else []}
    if kind == "prepared":
        await team.reserve(1)
        await team.change(GithubWorkItem, 1, unstarted_attempt=1)
    else:
        item = await team.add(1, **{
            "held": {}, "under_way": {"dispatch_status": "dispatched", "dispatch_nonce": "n"},  # a claim without a brief
            "mark": {"first_brief_at": JANUARY, "attention_disposition": MARK},
            "stopped": {"dispatch_status": "escalated", "github_updated_at": datetime(2027, 1, 1)}}[kind])
    if kind == "mark":  # delivered and reopened: done for v4.6.1, which looks only at the status of the item
        await team.add(5, dispatch_status="completed")
        github.answers[f"{ISSUES}/5"] = {**github.issue(5), "state_reason": "reopened"}

    assert await back() == ((0, {}) if kind == "stopped" else (1, {1: kind})), back.problems

    if kind in ("held", "prepared"):
        label_off(github, 1)
        assert await back() == (1, {1: "withdraw" if kind == "held" else "prepared"})
        if state == "paused":
            await team.poll()
        else:
            assert await back("--withdraw") == (0, {})
        assert (await team.seen())[1].dispatch_status == "cancelled"
    elif kind == "mark":
        await team.change(GithubWorkItem, item, attention_disposition=None)
    elif kind == "under_way":
        await team.change(GithubWorkItem, item, dispatch_status="merged")
    assert await back() == (0, {})


@pytest.mark.asyncio
async def test_ready_issue_without_an_item_and_without_a_stored_hold_is_found(team, back):  # noqa: F811
    await back.set_state("paused")
    team.github.listed = {1: [team.github.blocker(40)], 2: []}
    assert await back() == (1, {1: "held"}) and await team.seen() == {}


@pytest.mark.parametrize("state", ["repository off", "team off"])
@pytest.mark.asyncio
async def test_disabled_repository_and_team_without_a_leader_can_finish(team, back, state, capsys):  # noqa: F811
    await back.set_state(state)
    before = await back.seen_state()
    team.github.listed = {1: [team.github.blocker(40)]}
    await team.add(1)
    rows = await team.seen()
    assert await back() == (1, {1: "held"})
    assert await asyncio.to_thread(cli.main, ["before-downgrade"], client=team.github.client) == 1
    text = capsys.readouterr().out
    assert "LEFT #1 (held): " in text and "Take its ready label off. Then run this command with --withdraw." in text
    assert "Keep it switched off until its list is empty." in text
    label_off(team.github, 1)
    assert await back() == (1, {1: "withdraw"}) and await team.seen() == rows  # without the option nothing is written
    assert await back("--withdraw") == (0, {})
    assert await back.seen_state() == before


@pytest.mark.parametrize("fault, words", [("list", "ConnectError"), ("links", "links of #1"), ("absent", "issue #2")])
@pytest.mark.asyncio
async def test_incomplete_reading_is_never_safe(team, back, fault, words):  # noqa: F811
    await back.set_state("paused")
    failure = httpx.Response(502, json={})
    team.github.listed = {1: [team.github.blocker(40)]}
    if fault == "list":
        team.github.during[ISSUES] = AsyncMock(side_effect=httpx.ConnectError("no answer"))
    elif fault == "links":
        team.github.links_failure = failure
    else:
        await team.add(2)
        team.github.answers[f"{ISSUES}/2"] = failure
    assert (await back())[0] == 2
    assert len(back.problems) == 1 and words in back.problems[0]


@pytest.mark.asyncio
async def test_unpaused_team_is_refused(team, back):  # noqa: F811
    await back.set_state("on")
    await team.add(1)
    label_off(team.github, 1)
    rows = await team.seen()
    assert (await back())[0] == (await back("--withdraw"))[0] == 2
    assert "not paused" in back.problems[0] and await team.seen() == rows


@pytest.mark.parametrize("options", [(), ("--withdraw",)], ids=["check", "withdraw"])
@pytest.mark.asyncio
async def test_team_that_is_resumed_meanwhile_is_refused(team, back, options):  # noqa: F811
    await back.set_state("paused")
    await team.add(1)
    label_off(team.github, 1)
    rows = await team.seen()
    team.github.during[f"{ISSUES}/1"] = lambda: back.set_state("on")
    assert (await back(*options))[0] == 2
    assert await team.seen() == rows


@pytest.mark.parametrize("options", [(), ("--withdraw",)], ids=["check", "withdraw"])
@pytest.mark.parametrize("model, change", [
    (TeamGithubScope, {"dispatch_label": "new-ready"}), (TeamGithubScope, {"base_ref": "origin/next"}),
    (AgentTeamPreset, {"backlog_milestone": "Next"})], ids=["label", "branch", "milestone"])
@pytest.mark.parametrize("wal", ["there", "new"])  # the write-ahead log beside the database
@pytest.mark.asyncio
async def test_settings_that_change_meanwhile_are_never_safe(team, back, tmp_path, model, change, options, wal):  # noqa: F811
    """The answer is about the old settings. With the old label the item would be withdrawn; it has the new one."""
    await back.set_state("paused")
    if options:
        await team.add(1)
        team.github.answers[f"{ISSUES}/1"] = team.github.issue(1, labels=("new-ready",))
    rows, row_id = await team.seen(), team.ids.scope if model is TeamGithubScope else team.ids.preset
    team.github.during[ISSUES] = lambda: team.change(model, row_id, **change)
    if wal != "there":
        await team.store.kw["bind"].dispose()
    assert (tmp_path / "names.db-wal").exists() == (wal == "there")
    assert (await back(*options))[0] == 2 and "changed" in back.problems[0]
    assert await team.seen() == rows
    team.github.listed = {1: [team.github.blocker(40)]}
    team.github.changes[1] = {"milestone": {"number": 2, "title": "Next"}, "labels": [{"name": READY}, {"name": "new-ready"}]}
    assert await back() == (1, {1: "held"}), back.problems


def _event(kind, **values):
    return "factory_audit_events", dict(id=900, occurred_at=str(JANUARY), recorded_at=str(JANUARY), event_kind=kind,
                                        record_kind="observed", actor_kind="system", item_id=1, **values)


_NEW_LABEL = "UPDATE team_github_scopes SET dispatch_label = 'new-ready'"
_CHANGES = {  # one change of each kind of fact, as a second program makes it
    "nothing": "SELECT 1",
    "credential": "UPDATE team_github_scopes SET github_auth_mode = 'app'",
    "switch": "UPDATE team_github_scopes SET enabled = 0",
    **{column: f"UPDATE github_work_items SET {column} = {value}" for column, value in {
        "dispatch_status": "'pending'", "attention_disposition": "'{}'", "issue_number": 9, "pr_number": 7,
        "active_scope_revision": 1, "retry_requested_at": "NULL", "dispatch_nonce": "'n'", "dispatch_head_ref": "'h'",
        "dispatch_base_ref": "'b'", **dict.fromkeys(("github_updated_at", "milestone_replaced_at"), "'2026-02-02 00:00:00'"),
    }.items()},
    "start": f"UPDATE github_work_items SET first_brief_at = '{JANUARY}.000000'",
    "workspace": "UPDATE github_workspaces SET leased_item_id = 1",
    "approval": ("github_approval_requests", dict(
        work_item_id=1, request_kind="k", dispatch_nonce="n", approval_round=1, owner_member_id=1, leader_member_id=1,
        request_fingerprint="f", status="pending", created_at=str(JANUARY))),
    "move": _event("stopped_work_item_ended", source="github_end_stopped_item_service.end_stopped_item",
                   action_outcome="applied", after_values='{"outcome": "deferred"}'),
    "delivery": _event("delivery_evidence", source="s", delivery_outcome="delivered", context_snapshot=json.dumps(
        {"repo_owner": "Acme", "repo_name": "App", "issue_number": 40, "pr_number": 7})),
    "name": ("github_repository_names", dict(name="acme/old", repository_id=1, conflict=0, checked_at=str(JANUARY))),
}


def write(file, change):
    with sqlite3.connect(file) as db:
        if isinstance(change, str):
            db.execute(change)
        else:
            table, values = change
            db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                       tuple(values.values()))
    db.close()


@pytest.mark.parametrize("kind", _CHANGES)
@pytest.mark.asyncio
async def test_each_kind_of_fact_is_compared(team, back, tmp_path, kind):  # noqa: F811
    await back.set_state("paused")
    await team.add(1, dispatch_status="escalated", retry_requested_at=JANUARY, github_updated_at=datetime(2027, 1, 1))
    await team.store.kw["bind"].dispose()
    before = {file.name: file.read_bytes() for file in tmp_path.glob("names.db*")}
    team.github.during[ISSUES] = AsyncMock(side_effect=lambda: write(tmp_path / "names.db", _CHANGES[kind]))
    code, _ = await back()
    if kind == "nothing":
        assert code == 0 and {file.name: file.read_bytes() for file in tmp_path.glob("names.db*")} == before
    else:
        assert code == 2 and "changed" in back.problems[0]


@pytest.mark.asyncio
async def test_facts_have_every_column_that_the_check_reads(team, back, monkeypatch):  # noqa: F811
    read, now = {"_facts": set(), "_check_scope": set()}, []

    def watch(name, real):
        async def watched(*args, **options):
            now.append(name)
            try:
                return await real(*args, **options)
            finally:
                now.pop()
        monkeypatch.setattr(cli, name, watched)

    def note(_connection, _cursor, statement, *_):
        if now:
            read[now[-1]].update(re.findall(r"\b([a-z_]+s\.[a-z_]+)\b", statement))

    for name in read:
        watch(name, getattr(cli, name))
    await back.set_state("paused")
    await team.add(2, attention_disposition=MARK)
    await team.add(3, dispatch_status="escalated")  # a change of its issue starts it again
    team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state_reason": "reopened"}
    team.github.listed = {1: [team.github.blocker(40)], 2: [], 3: []}
    event.listen(Engine, "before_cursor_execute", note)
    try:
        assert await back() == (1, {1: "held", 2: "held"}), back.problems
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    assert len({column.split(".")[0] for column in read["_check_scope"]}) == 9
    assert read["_check_scope"] - read["_facts"] == set()


@pytest.mark.parametrize("case", ["same size and time", "replaced", "first lookup", "second lookup", "second reading"])
@pytest.mark.asyncio
async def test_second_reading_does_not_trust_the_file(team, back, tmp_path, monkeypatch, case):  # noqa: F811
    file, real = tmp_path / "names.db", os.stat
    await back.set_state("paused")
    if case != "replaced":  # there the log of the old file is still there
        await team.store.kw["bind"].dispose()
    old, times = sqlite3.connect(file, check_same_thread=False), real(file)
    if case == "replaced":  # with pages in it, every new program would still read the old state
        old.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def stat(path, *args, **options):
        if str(path).endswith("-wal"):
            raise OSError(errno.EIO, "simulated")
        return real(path, *args, **options)

    def change():
        if case == "replaced":
            old.execute("VACUUM INTO ?", (str(tmp_path / "new.db"),))
            write(tmp_path / "new.db", _NEW_LABEL)
            os.replace(tmp_path / "new.db", file)
        elif case == "second reading":
            monkeypatch.setattr(cli, "_facts", AsyncMock(side_effect=RuntimeError("private text")))
        elif case == "second lookup":  # the commit is only in the log
            old.executescript(_NEW_LABEL)
            monkeypatch.setattr(os, "stat", stat)
        elif case == "same size and time":
            write(file, _NEW_LABEL)
            os.utime(file, ns=(times.st_atime_ns, times.st_mtime_ns))

    if case == "first lookup":
        monkeypatch.setattr(os, "stat", stat)
    team.github.during[ISSUES] = AsyncMock(side_effect=change)
    code, _ = await back()
    monkeypatch.setattr(os, "stat", real)
    old.close()
    assert code == 2 and ("OSError" if case == "first lookup" else "changed") in back.problems[0]
    assert "private text" not in str(back.report)


@pytest.mark.asyncio
async def test_item_that_the_poll_makes_meanwhile_is_never_safe(team, back):  # noqa: F811
    """A paused team still polls. So an item can appear while the check reads another repository."""
    await back.set_state("paused")
    async with team.store() as db:
        db.add(TeamGithubScope(id=0, preset_id=team.ids.preset, repo_owner="Acme", repo_name="First", repo_path="/fixture"))
        await db.commit()
    first = "/repos/Acme/First"
    team.github.listed = {1: [team.github.blocker(40)]}
    team.github.answers |= {
        f"{first}/issues": [], first: {"id": 2, "full_name": "Acme/First", "default_branch": "main"},
        f"{first}/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "e" * 40}}}
    team.github.during[f"{first}/issues"] = lambda: team.add(1)
    assert (await back())[0] == 2 and "changed" in back.problems[0]
    assert await back() == (1, {1: "held"})


@pytest.mark.asyncio
async def test_requested_retry_that_waits_for_its_workspace_is_found(team, back):  # noqa: F811
    await back.set_state("paused")
    await team.reserve(1)
    await team.change(GithubWorkItem, 1, unstarted_attempt=1, dispatch_status="escalated", retry_requested_at=JANUARY,
                      github_updated_at=datetime(2027, 1, 1))
    team.github.listed = {1: [team.github.blocker(40)]}
    assert await back() == (1, {1: "held"})


@pytest.mark.parametrize("before", ["cancelled", "pending", "escalated", "merged"])
@pytest.mark.asyncio
async def test_item_of_another_team_keeps_an_issue_out_only_when_it_is_merged(team, back, capsys, before):  # noqa: F811
    """v4.6.1 can end the item of the first team, or free its workspace. Then the second team starts the issue."""
    await back.set_state("paused")
    async with team.store.begin() as db:
        db.add(AgentTeamPreset(id=50, name="Second", autonomy_enabled=True, dispatch_paused=True, backlog_milestone="Two"))
        await db.flush()
        db.add(TeamGithubScope(id=60, preset_id=50, repo_owner="Acme", repo_name="App", repo_path="/fixture"))
    await team.change(AgentTeamPreset, team.ids.preset, backlog_milestone="One")
    team.github.changes[1]["milestone"] = {"title": "Two", "number": 2}  # the issue moved
    team.github.listed = {1: [team.github.blocker(40)]}
    item = await team.add(1, dispatch_status=before)
    if before == "cancelled":
        await team.change(GithubWorkspace, team.ids.workspace, leased_item_id=item)

    assert await back() == ((0, {}) if before == "merged" else (1, {1: "held"})), back.problems

    code = await asyncio.to_thread(cli.main, ["before-upgrade", "--json"], client=team.github.client)
    report = json.loads(capsys.readouterr().out)
    assert (code, [entry["held"] for entry in report["repositories"]]) == (0, [[], []])  # as the next poll does it


@pytest.mark.asyncio
async def test_label_that_came_back_is_found_by_the_second_run(team, back):  # noqa: F811
    await back.set_state("repository off")
    await team.add(1)
    label_off(team.github, 1)
    assert await back("--withdraw") == (0, {})
    team.github.listed = {1: [team.github.blocker(40)]}
    assert await back() == (1, {1: "held"})


def test_withdraw_belongs_to_the_way_back():
    assert cli.main(["before-upgrade", "--withdraw"]) == 3


_V461 = """
import asyncio
from sqlalchemy import select
from app.database import AsyncSessionLocal, engine, init_db
from app.models.database import AgentTeamPreset, GithubWorkItem


async def main():
    await init_db()
    async with AsyncSessionLocal() as db:
        item = await db.scalar(select(GithubWorkItem))
        item.status_note = "written by v4.6.1"
        db.add(GithubWorkItem(scope_id=item.scope_id, issue_number=78, issue_title="t", issue_url="u",
                              github_updated_at=item.github_updated_at))
        await db.commit()
        assert (await db.scalar(select(AgentTeamPreset))).dispatch_paused is True
    await engine.dispose()


asyncio.run(main())
"""


def test_a_v461_controller_opens_the_upgraded_database(v461_schema, tmp_path):  # noqa: F811
    database, old = tmp_path / "synth_city.db", tmp_path / "old"
    database.write_bytes(v461_schema)

    def run(source, script):
        subprocess.run([sys.executable, "-B", "-c", script], cwd=tmp_path, check=True, capture_output=True, timeout=120,
                       env={"HOME": str(tmp_path), "PATH": "", "PYTHONPATH": str(source)})

    run(BACKEND, "import asyncio, app.database as d; asyncio.run(d.init_db()); asyncio.run(d.engine.dispose())")
    for one in (row(TEAM, dispatch_paused=1), SCOPE, ITEM):
        write(database, one)
    with sqlite3.connect(database) as db:
        assert "first_brief_at" in {column[1] for column in db.execute("PRAGMA table_info(github_work_items)")}
    db.close()
    archive = subprocess.check_output(["git", "archive", V461_SOURCE_SHA, "backend/app", "backend/mcp_shim"],
                                      cwd=BACKEND.parent)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(old, filter="data")

    run(old / "backend", _V461)

    with sqlite3.connect(database) as db:
        assert db.execute("SELECT issue_number, status_note FROM github_work_items ORDER BY id").fetchall() == [
            (77, "written by v4.6.1"), (78, None)]
        assert db.execute("SELECT dispatch_paused FROM agent_team_presets").fetchall() == [(1,)]
    db.close()
