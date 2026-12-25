"""`synth-city dependencies before-upgrade` against a database that the real v4.6.1 source made.

GitHub is a fake that has only reading methods.
"""
import asyncio
from datetime import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from app import upgrade_bootstrap as upgrade
from app.cli import dependencies as cli
from app.config import settings
from app.models.database import AgentTeamPreset
from app.services.github_client import GithubClientResponseError
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - the fixtures of the gated poll
    ISSUES, JANUARY, READY, host_has_enough_memory, no_discovered_panes, reason, store, team,
)
from tests.upgrade.test_upgrade_check import ITEM, SCOPE, TEAM, row, v461_schema  # noqa: F401 - a fixture
from tests.upgrade.v461_fixture import BACKEND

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
