"""#2719: a GitHub, a team and a launcher for the chain of dependencies.

The poll, the watcher, the gate, the dispatcher, the verification, the closing job, the campaign reading job, the
database and git are the real ones. GitHub is a fake behind the real client, and the launch starts nothing.
"""
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, GithubWorkItem, GithubWorkspace, TeamGithubScope,
)
from app.services import dependency_facts, factory_audit_service, github_issue_closure_service, shared_read_cache
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.agent_team_summary_service import agent_team_summary_service
from app.services.campaign_reading_job import CampaignReadingJob
from app.services.dependency_rules import from_json
from app.services.github_client import GithubClient, github_client
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_verification_service import GithubVerificationService
from app.services.github_watcher_service import GithubWatcherService
from app.services.github_workspace_service import github_workspace_service
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture
from tests.auth_clients import gated_app, member

REPOSITORY = "Acme/App"
ROOT = f"/repos/{REPOSITORY}"
READY, AREA = "albiex-synth-city-ready", "area:app"


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        check=True, capture_output=True, text=True).stdout.strip()


def now():
    return datetime.now(timezone.utc).isoformat()


class Killed(BaseException):
    """The process of the controller ends at this point."""


class FakeGithub:
    """Issues, links, pull requests and comments of one repository. Its commits are those of a real repository.

    An unexpected request fails the test.
    """

    def __init__(self, origin):
        self.origin, self.issues, self.pulls, self.comments = origin, {}, {}, {}
        self.lost_close = set()  # the issues whose next close takes effect and then loses its reply
        self.client = GithubClient(httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(self._answer)), token="fixture")

    def create(self, number, *blockers, ready=True):
        self.issues[number] = SimpleNamespace(
            state="open", reason=None, reopened_at=None, updated_at=now(), blockers=list(blockers),
            labels={AREA, READY} if ready else {AREA})

    def change(self, number, **values):
        self.issues[number].__dict__.update(values, updated_at=now())

    def label(self, number, on=True):
        labels = self.issues[number].labels
        self.change(number, labels=labels | {READY} if on else labels - {READY})

    def close(self, number, reason="completed"):
        self.change(number, state="closed", reason=reason)

    def reopen(self, number):
        self.change(number, state="open", reason="reopened", reopened_at=now())

    def merge(self, number):
        """A person merges the pull request."""
        pull = self.pulls[number]
        git(self.origin, "merge", "--quiet", "--no-ff", "-m", f"Merge #{number}", pull["head"]["sha"])
        pull |= {"state": "closed", "merged": True, "merged_at": now(),
                 "merge_commit_sha": git(self.origin, "rev-parse", "main")}

    def open_pull(self, number, head, base):
        repository = {"full_name": REPOSITORY}
        self.pulls[number] = {
            "number": number, "state": "open", "draft": False, "merged": False, "merged_at": None,
            "merge_commit_sha": None, "html_url": f"https://github.com/{REPOSITORY}/pull/{number}",
            "head": {"ref": head, "sha": git(self.origin, "rev-parse", head), "repo": repository},
            "base": {"ref": base, "repo": repository}, "user": {"login": "builder"}, "labels": []}

    def _issue(self, number):
        issue = self.issues[number]
        return {"number": number, "title": f"Issue {number}", "state": issue.state, "state_reason": issue.reason,
                "milestone": {"number": 7, "title": "current"}, "updated_at": issue.updated_at,
                "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
                "repository_url": f"https://api.github.com{ROOT}",
                "labels": [{"name": name} for name in sorted(issue.labels)],
                "issue_dependencies_summary": {"total_blocked_by": len(issue.blockers)}}

    def _graphql(self, query, variables):
        if "fragment closing" in query:  # nobody but the factory delivers here
            none = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
            return {"databaseId": 1, "nameWithOwner": REPOSITORY} | {
                f"i{number}": {"number": number, "closedByPullRequestsReferences": none, "timelineItems": none}
                for number in map(int, re.findall(r"i(\d+): issue\(", query))}
        if "REOPENED_EVENT" in query:
            number = variables["number"]
            events = [{"createdAt": at}] if (at := self.issues[number].reopened_at) else []
            return {"nameWithOwner": REPOSITORY, "issue": {"number": number, "timelineItems": {"nodes": events}}}
        assert "blockedBy" in query, query
        answer = {}
        for number in map(int, re.findall(r"i(\d+): issue\(", query)):
            blockers = [{
                "number": each, "title": f"Issue {each}", "state": self.issues[each].state.upper(),
                "stateReason": (self.issues[each].reason or "").upper() or None,
                "repository": {"databaseId": 1, "nameWithOwner": REPOSITORY},
            } for each in self.issues[number].blockers]
            answer[f"i{number}"] = {
                "number": number, "issueDependenciesSummary": {"totalBlockedBy": len(blockers)},
                "blockedBy": {"totalCount": len(blockers), "pageInfo": {"hasNextPage": False}, "nodes": blockers}}
        return answer

    async def _answer(self, request):
        method, path, query = request.method, request.url.path, request.url.params
        body = json.loads(request.content) if request.content else {}
        part = path.removeprefix(ROOT)
        answer = None
        if path == "/graphql":
            answer = {"data": {"repository": self._graphql(body["query"], body["variables"])}}
        elif path.lower() == ROOT.lower():
            answer = {"id": 1, "full_name": REPOSITORY, "default_branch": "main"}
        elif part == "/milestones":
            answer = [{"number": 7, "title": "current"}]
        elif part == "/issues":
            answer = [self._issue(number) for number, issue in sorted(self.issues.items())
                      if "labels" not in query or (issue.state == "open" and query["labels"] in issue.labels)]
        elif match := re.fullmatch(r"/issues/(\d+)", part):
            number = int(match[1])
            if method == "PATCH":
                self.close(number, body["state_reason"])
                if number in self.lost_close:
                    self.lost_close.remove(number)
                    raise httpx.ReadTimeout("the reply is lost", request=request)
            answer = self._issue(number) if number in self.issues else None
        elif match := re.fullmatch(r"/issues/(\d+)/comments", part):
            answer = self.comments.setdefault(int(match[1]), [])
            if method == "POST":
                answer.append({"id": sum(map(len, self.comments.values())) + 1, "body": body["body"]})
                answer = answer[-1]
        elif match := re.fullmatch(r"/pulls/(\d+)", part):
            answer = self.pulls.get(int(match[1]))
        elif match := re.fullmatch(r"/git/ref/heads/(.+)", part):
            answer = {"ref": f"refs/heads/{match[1]}",
                      "object": {"type": "commit", "sha": git(self.origin, "rev-parse", match[1])}}
        elif match := re.fullmatch(r"/compare/(\w+)\.\.\.(\w+)", part):
            base, head = match.groups()
            common = git(self.origin, "merge-base", base, head)
            status = ("identical" if base == head else "ahead" if common == base
                      else "behind" if common == head else "diverged")
            answer = {"url": f"https://api.github.com{path}", "base_commit": {"sha": base},
                      "merge_base_commit": {"sha": common}, "status": status}
        if answer is None:
            pytest.fail(f"Unexpected GitHub request: {method} {path}")
        return httpx.Response(201 if method == "POST" and path != "/graphql" else 200, json=answer)


class World:
    """A team with a Leader, two builders and six workspaces, so that only a dependency can keep an issue waiting."""

    def __init__(self, maker, tmp_path, monkeypatch):
        self.maker, self.folder, self.monkeypatch = maker, tmp_path, monkeypatch
        self.origin, self.launched = tmp_path / "origin", []
        self.started = []  # the issues that the last poll started
        self.caller, self.hours = None, 0  # the hours that the reading job has seen pass

    async def build(self):
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        (self.origin / "start").write_text("start")
        git(self.origin, "add", "start")
        git(self.origin, "commit", "--quiet", "-m", "start")
        clone = self.folder / "clone"
        git(self.folder, "clone", "--quiet", str(self.origin), str(clone))
        self.github = FakeGithub(self.origin)
        async with self.maker() as db:
            preset = AgentTeamPreset(name="Team", autonomy_enabled=True)
            db.add(preset)
            await db.flush()
            slots = [AgentTeamSlot(
                preset_id=preset.id, position=position, display_name=name, provider="codex-cli", repo_id="app",
                repo_path=str(clone), repo_name="app", area_labels=[AREA] if position else None,
            ) for position, name in enumerate(["Leader", "Builder", "Second builder"])]
            scope = TeamGithubScope(preset_id=preset.id, repo_owner="Acme", repo_name="App", repo_path=str(clone),
                                    base_ref="origin/main", merge_policy="auto")
            db.add_all([*slots, scope])
            await db.flush()
            preset.leader_slot_id = slots[0].id
            for number in range(6):
                path = self.folder / f"workspace-{number}"
                git(clone, "worktree", "add", "--quiet", "--detach", str(path), "origin/main")
                db.add(GithubWorkspace(scope_id=scope.id, path=str(path)))
            campaign = Campaign(
                preset_id=preset.id, selector="milestone:current", started_at=datetime(2026, 9, 1),
                team_context_key=await factory_audit_service.context_key_for(db, "team", preset.id))
            db.add(campaign)
            await db.commit()
            self.preset, self.scope, self.campaign = preset.id, scope.id, campaign.id
        self.restart()

    def restart(self):
        """What another controller process has: the database and GitHub, and nothing that was in memory."""
        self.monkeypatch.setattr(dependency_facts, "_COMPARED", {})
        self.monkeypatch.setattr(dependency_facts, "_NEXT", {})
        self.monkeypatch.setattr(agent_team_summary_service, "campaign", AgentTeamCampaignService())
        agent_team_summary_service._cache.clear()
        self.reader = CampaignReadingJob(clock=lambda: datetime.now(timezone.utc) + timedelta(hours=self.hours))
        self.scheduler = GithubDispatchScheduler(
            watcher=GithubWatcherService(), verification=GithubVerificationService())

    async def _launch(self, _db, _preset, request):
        (brief,) = request.slot_prompt_overrides.values()
        self.launched.append(int(re.search(r"/issues/(\d+)", brief)[1]))
        return SimpleNamespace(launch_id=None, items=[SimpleNamespace(status="created", error=None, tmux_target=None)])

    async def rows(self):
        """The current work items by their issue number."""
        async with self.maker() as db:
            found = await db.execute(select(GithubWorkItem.__table__).order_by(GithubWorkItem.id))
            return {row.issue_number: row for row in found}

    async def poll(self):
        """One round of the scheduler and of the reading job, and then what every page must show."""
        before = len(self.launched)
        async with self.maker() as db:
            await self.scheduler.run_repo_once(
                db, "Acme", "App", client=self.github.client, launcher=self._launch)
        self.hours += 1  # so that the next reading of the campaign is due
        await self.reader.poll_once(client=self.github.client, sessions=self.maker)
        self.started = self.launched[before:]
        await self.check()
        return self.started

    async def check(self):
        """The three pages show one count, and a held issue has no builder, workspace or place in the order."""
        agent_team_summary_service._cache.clear()
        summary = await self.caller.get(f"/api/v1/agent-teams/presets/{self.preset}/summary")
        work = await self.caller.get("/api/v1/factory/work-items", params={"campaign_id": self.campaign})
        assert summary.status_code == work.status_code == 200, (summary.text, work.text)
        # The Overview card and the team row are both drawn from the campaign of the team summary.
        card, page = summary.json()["campaign"], work.json()["campaign"]
        assert (card["counts"], card["done_count"], card["in_scope_count"]) == (
            page["counts"], page["done"], page["in_scope"])
        rows = await self.rows()
        async with self.maker() as db:
            leased = set(await db.scalars(select(GithubWorkspace.leased_item_id)))
        ordered = {each["issue_number"] for each in card["dispatch_order"]}
        for number in self.held(rows):
            row = rows[number]
            assert (row.owner_slot_id, row.id in leased, number in ordered) == (None, False, False), number
        self.count = (card["done_count"], card["in_scope_count"])
        self.problems = summary.json()["dependency_problems"]

    @staticmethod
    def held(rows):
        """Each held issue that was not withdrawn, with the reason and the blockers that are not done."""
        found = {}
        for number, row in rows.items():
            hold = row.dependency_hold and from_json(row.dependency_hold).hold
            if hold and row.dispatch_status != "cancelled":
                found[number] = (hold.reason, sorted(each.blocker.number for each in hold.blockers))
        return found

    async def deliver(self, number):
        """The builder of the issue pushes its work and reports its pull request, and a person merges it."""
        row = (await self.rows())[number]
        async with self.maker() as db:
            path = await db.scalar(select(GithubWorkspace.path).where(GithubWorkspace.leased_item_id == row.id))
        git(path, "switch", "--quiet", "-C", row.dispatch_head_ref)
        Path(path, f"issue-{number}").write_text(str(number))
        git(path, "add", f"issue-{number}")
        git(path, "commit", "--quiet", "-m", f"issue {number}")
        git(path, "push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{row.dispatch_head_ref}")
        pull = 100 + number
        self.github.open_pull(pull, row.dispatch_head_ref, "main")
        async with self.maker() as db:
            item = await db.get(GithubWorkItem, row.id)
            scope = await db.get(TeamGithubScope, self.scope)
            await self.scheduler.verification.report_pr_opened(db, item, scope, pull, self.github.client)
            await db.commit()
        self.github.merge(pull)
        return self.github.pulls[pull]["merge_commit_sha"]


@pytest_asyncio.fixture
async def world(store, tmp_path, monkeypatch):  # noqa: F811
    # No test talks to tmux or to github.com, and the pages never ask GitHub.
    for name in ("monitor_dispatched", "monitor_continuation", "monitor_recovery", "remind_held_leases"):
        monkeypatch.setattr(github_dispatch_service, name, AsyncMock())
    for path in ("github_coordination_service.github_coordination_service.reconcile",
                 "github_owner_followup_service.github_owner_followup_service.poll",
                 "campaign_design_review_service.reconcile_scope"):
        monkeypatch.setattr(f"app.services.{path}", AsyncMock())
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock(return_value=True))
    monkeypatch.setattr(github_dispatch_service, "_available_memory_mb", lambda: 999_999)
    monkeypatch.setattr(github_dispatch_service, "_resolve_pane_pid", lambda _target: None)
    monkeypatch.setattr("app.services.agent_mail_service.discover_agent_sessions", lambda: [])
    monkeypatch.setattr(github_client, "_client", lambda: pytest.fail("a page asked GitHub"))
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 0)
    monkeypatch.setattr(github_issue_closure_service, "_RETRY_DELAY", timedelta(0))  # a lost close runs again
    built = World(store, tmp_path, monkeypatch)
    await built.build()
    with gated_app(store) as app:
        async with store() as db, member(app, db) as caller:
            built.caller = caller
            yield built
    await built.github.client._http.aclose()
