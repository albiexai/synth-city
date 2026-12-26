"""#2693 (DP-D6b): the reading job decides for the pages what each unfinished campaign issue waits for.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import ast
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

import app.services as services
from app.config import Settings
from app.models.database import AgentTeamPreset, DependencyDisplayDecision, GithubWorkItem, TeamGithubScope
from app.services import campaign_reading_job as job_module
from app.services import campaign_record_service as campaigns
from app.services import dependency_display_service as display
from app.services import dependency_facts as facts
from app.services import github_client as client_module
from app.services.dependency_display_service import load_display
from app.services.factory_audit_service import derive_actor
from app.services.github_offline import OfflineCampaignClient
from app.services.github_rate_limit_service import GithubRateLimitService
from tests.agent_teams.test_campaign_reading import T1, _issue
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_issue_links import answer, node
from tests.agent_teams.test_merge_proofs import HEAD, NEXT_HEAD, GitHub, _delivered, sha
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

MINUTE = timedelta(minutes=1)
WAITS, NOT_IN_BASE = "blocked", "merge_not_in_base"


class Campaign(GitHub):
    """A GitHub with the milestone v4.7 of acme/app, the links of its issues, and one head for each branch."""

    def __init__(self, store):  # noqa: F811
        super().__init__(store)
        self.heads, self.issues, self.links = {"main": HEAD}, {}, {}
        self.links_fail, self.remaining, self.during, self.sessions = False, None, None, []

    def add(self, number, *blockers, state="open", reason=None):
        """An issue, with the numbers of the issues that block it."""
        self.issues[number] = _issue(
            number, state=state, state_reason=reason, html_url=f"https://github.com/Acme/App/issues/{number}",
            issue_dependencies_summary={"total_blocked_by": len(blockers)})
        self.links[number] = answer(number, *(
            node(each, repository={"databaseId": 1, "nameWithOwner": "Acme/App"}) for each in blockers))

    async def answer(self, request):
        path = request.url.path
        assert not any(db.in_transaction() for db in self.sessions), path
        if path.endswith("/milestones"):
            return httpx.Response(200, json=[{"number": 7, "title": "v4.7"}])
        if path.endswith("/issues"):
            return httpx.Response(200, json=list(self.issues.values()))
        if path == "/graphql":
            wanted = [number for number in self.links if f"i{number}:" in json.loads(request.content)["query"]]
            return httpx.Response(502) if self.links_fail else httpx.Response(200, json={
                "data": {"repository": {f"i{number}": self.links[number] for number in wanted}}})
        if self.during:
            during, self.during = self.during, None
            await during()
        if "/git/ref/heads/" in path:
            self.branch = path.rsplit("/", 1)[1]
            self.head = self.heads[self.branch]
        response = await super().answer(request)
        if self.remaining is not None:
            response.headers.update({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": str(self.remaining),
                                     "x-ratelimit-reset": str(int((T1 + timedelta(hours=9)).timestamp()))})
        return response


@pytest_asyncio.fixture
async def factory(store, monkeypatch):  # noqa: F811
    """Teams in a database, and rounds of the reading job against the GitHub of the test."""
    now = [T1]
    limits = GithubRateLimitService(now=lambda: now[0])
    for module in (client_module, job_module, display):
        monkeypatch.setattr(module, "github_rate_limit_service", limits)
    monkeypatch.setattr(facts, "_COMPARED", {})
    monkeypatch.setattr(facts, "_NEXT", {})

    github = Campaign(store)

    def sessions():
        github.sessions.append(store())
        return github.sessions[-1]

    def job():
        return job_module.CampaignReadingJob(interval_seconds=60, clock=lambda: now[0])

    made = SimpleNamespace(github=github, store=store, job=job(), sessions=sessions)

    async def team(name="team", branch="main"):
        async with store() as db:
            preset = AgentTeamPreset(name=name, autonomy_enabled=False)
            db.add(preset)
            await db.flush()
            scope = TeamGithubScope(preset_id=preset.id, repo_owner="Acme", repo_name="App", repo_path="/fixture",
                                    base_ref=branch, enabled=False)
            db.add(scope)
            await db.commit()
            await campaigns.start(db, preset.id, "milestone:v4.7", started_at=T1,
                                  actor=derive_actor(actor_kind="operator"))
            return scope.id

    async def item(scope_id, number, status="pending", **values):
        async with store.begin() as db:
            found = await db.scalar(select(GithubWorkItem).where(
                GithubWorkItem.scope_id == scope_id, GithubWorkItem.issue_number == number))
            if found is None:
                found = GithubWorkItem(scope_id=scope_id, issue_number=number, issue_title="Fixture",
                                       issue_url="https://example.invalid/i", github_updated_at=JANUARY)
                db.add(found)
            for name, value in {"dispatch_status": status, **values}.items():
                setattr(found, name, value)

    async def change(scope_id, **values):
        async with store.begin() as db:
            await db.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(**values))

    async def poll(later=2 * MINUTE):
        """One round after ``later``. The GitHub paths that a decision asked for."""
        now[0] += later
        before = len(github.sent)
        await made.job.poll_once(client=github.client, sessions=sessions)
        return github.sent[before:]

    async def decisions(*scope_ids):
        """By scope and issue: why it is held, or the reason of its warning in brackets, or None."""
        async with store() as db:
            found = await load_display(db, scope_ids)
        return {key: each.hold.reason if each.hold else [each.warning.reason] if each.warning else None
                for key, each in found.items()}

    def restart():
        facts._COMPARED.clear()
        made.job = job()

    vars(made).update(team=team, item=item, change=change, poll=poll, decisions=decisions, restart=restart)
    yield made
    await github.client._http.aclose()


async def _merged_elsewhere(factory, *numbers):
    """These issues are merged by another team, but the head of main does not have the merges."""
    await _delivered(factory.store, numbers)
    factory.github.contained = {HEAD: set()}


async def test_unlabelled_issue_behind_a_merge_in_another_branch_has_a_reason(factory):
    await _merged_elsewhere(factory, 7)
    scope = await factory.team()
    factory.github.add(1, 7)
    factory.github.add(2, 3)
    factory.github.add(3)

    await factory.poll()

    assert await factory.decisions(scope) == {(scope, 1): NOT_IN_BASE, (scope, 2): WAITS, (scope, 3): None}


async def test_disabled_scope_recovers_its_decisions_after_a_restart(factory):
    await _merged_elsewhere(factory, 7)
    scope = await factory.team()  # its repository and its autonomy are off
    factory.github.add(1, 7)
    await factory.poll()

    factory.restart()
    assert await factory.decisions(scope) == {(scope, 1): NOT_IN_BASE}  # it is stored
    factory.github.heads["main"] = NEXT_HEAD  # and this head has the merge
    await factory.poll()
    assert await factory.decisions(scope) == {(scope, 1): None}


async def test_two_teams_with_two_branches_get_two_decisions(factory):
    await _delivered(factory.store, [7])
    factory.github.heads["next"] = NEXT_HEAD
    factory.github.contained = {HEAD: set(), NEXT_HEAD: {sha(7)}}
    one, two = await factory.team("one"), await factory.team("two", "next")
    factory.github.add(1, 7)

    await factory.poll()

    assert await factory.decisions(one, two) == {(one, 1): NOT_IN_BASE, (two, 1): None}
    assert await factory.decisions(two) == {(two, 1): None}


async def test_dispatch_never_imports_display():
    folder = Path(services.__path__[0])
    for name in ("github_dispatch_service", "dependency_gate", "dependency_hold_service", "dependency_facts",
                 "dependency_rules", "unstarted_release", "ready_list_service"):
        tree = ast.parse((folder / f"{name}.py").read_text())
        named = {part for each in ast.walk(tree) if isinstance(each, ast.Import | ast.ImportFrom)
                 for part in [*(getattr(each, "module", None) or "").split("."),
                              *(part for alias in each.names for part in alias.name.split("."))]}
        used = {each.attr for each in ast.walk(tree) if isinstance(each, ast.Attribute)}
        assert not {"dependency_display_service", "load_display", "load_links", "*"} & named, name
        assert not {"load_display", "load_links", "DependencyDisplayDecision", "GithubIssueLinks"} & used, name


def _other_controller(factory, after, change):
    """A whole round of another controller, ``after`` T1, while the round of this one waits for GitHub."""
    async def whole_round():
        change()
        newer = job_module.CampaignReadingJob(interval_seconds=60, clock=lambda: T1 + after)
        await newer.poll_once(client=factory.github.client, sessions=factory.store)

    factory.github.during = whole_round


@pytest.mark.parametrize("marked", [True, False])  # False: the rows are from before the mark of the newest round
async def test_older_decision_never_replaces_a_newer_one(factory, marked):
    scope = await factory.team()
    factory.github.add(1, 3)

    def unblock():
        factory.github.links[1] = answer(1)
        factory.github.add(2, 3)

    _other_controller(factory, timedelta(hours=1), unblock)
    if not marked:
        whole_round = factory.github.during

        async def unmarked_round():
            await whole_round()
            async with factory.store.begin() as db:
                await db.execute(delete(DependencyDisplayDecision).where(DependencyDisplayDecision.issue_number == 0))

        factory.github.during = unmarked_round
    await factory.poll()

    assert factory.github.during is None
    assert await factory.decisions(scope) == {(scope, 1): None, (scope, 2): WAITS}
    if not marked:
        return

    await factory.poll(later=timedelta(hours=2))

    def close():  # issue 1 has a decision, issue 4 has none yet
        factory.github.add(1, 3, state="closed")
        factory.github.add(4, 3, state="closed")

    factory.github.add(4, 3)
    _other_controller(factory, timedelta(hours=4), close)
    await factory.poll(later=10 * MINUTE)
    assert factory.github.during is None
    assert await factory.decisions(scope) == {(scope, 2): WAITS}

    factory.github.add(1, 3, reason="reopened")
    await factory.poll(later=timedelta(hours=3))
    assert await factory.decisions(scope) == {(scope, 1): WAITS, (scope, 2): WAITS}


async def test_finished_work_has_no_decision(factory):
    scope = await factory.team()
    for number in (1, 2, 4, 5, 6):
        factory.github.add(number, 3, state="closed" if number > 4 else "open")
    await factory.item(scope, 2, "in_progress", first_brief_at=JANUARY)
    await factory.item(scope, 5, "escalated")  # closed on GitHub, but the factory still works on it
    await factory.item(scope, 6, "in_progress", milestone_replaced_at=JANUARY)
    await factory.poll()
    assert await factory.decisions(scope) == {
        (scope, 1): WAITS, (scope, 2): [WAITS], (scope, 4): WAITS, (scope, 5): WAITS}

    await factory.item(scope, 2, "completed", first_brief_at=JANUARY)  # the issue is still open
    factory.github.add(7, 3, reason="reopened")  # its row stays the delivered one
    await factory.item(scope, 7, "completed", first_brief_at=JANUARY)
    await factory.item(scope, 5, "cancelled")
    factory.github.add(4, 3, state="closed")
    await factory.poll()
    assert await factory.decisions(scope) == {(scope, 1): WAITS, (scope, 7): WAITS}


async def test_unread_links_are_never_no_links(factory):
    scope = await factory.team()
    factory.github.add(1, 3)
    await factory.job._display.refresh(factory.github.client, factory.store, {scope: {1: False}})
    assert await factory.decisions(scope) == {}  # nobody has tried to read them
    factory.github.links_fail = True
    await factory.poll()
    assert await factory.decisions(scope) == {(scope, 1): "links_unread"}


@pytest.mark.parametrize("changed", [{"base_ref": "next"}, {"repo_name": "Moved"}])
async def test_decision_belongs_to_the_repository_and_the_branch_of_the_scope(factory, changed):
    scope = await factory.team()
    factory.github.add(1, 3)
    await factory.poll()
    await factory.change(scope, **changed)
    assert await factory.decisions(scope) == {}

    await factory.change(scope, base_ref="main", repo_name="App")
    assert await factory.decisions(scope) == {(scope, 1): WAITS}
    factory.github.add(1, 3, 4)
    factory.github.during = lambda: factory.change(scope, **changed)
    await factory.poll()
    async with factory.store() as db:
        stored = await db.scalar(select(DependencyDisplayDecision.evaluation).where(
            DependencyDisplayDecision.issue_number == 1))
    assert factory.github.during is None and len(stored["results"]) == 1  # the round wrote nothing


async def test_limit_keeps_the_decisions_that_it_cut_off(factory, monkeypatch):
    await _merged_elsewhere(factory, 7, 8)
    scope = await factory.team()
    factory.github.add(1, 7)
    factory.github.add(2, 8)
    await factory.poll()
    before = {(scope, 1): NOT_IN_BASE, (scope, 2): NOT_IN_BASE}

    factory.github.heads["main"], factory.github.compare_fails = NEXT_HEAD, httpx.Response(429)
    factory.github.add(3, 9)
    await factory.poll()
    assert await factory.decisions(scope) == {**before, (scope, 3): WAITS}  # this one needs no proof

    factory.github.compare_fails = None
    monkeypatch.setattr(display, "ROUND_REQUESTS", 3)  # the repository, the head and one merge
    await factory.poll()
    assert sorted((await factory.decisions(scope)).values(), key=str) == [None, WAITS, NOT_IN_BASE]
    await factory.poll()  # the round was cut off, so the next one does not wait ten minutes
    assert await factory.decisions(scope) == {(scope, 1): None, (scope, 2): None, (scope, 3): WAITS}
    assert facts._NEXT == {}  # the turn of the poll

    # A round that the limit cut off is still the newest one: an older round that ends late adds nothing.
    monkeypatch.setattr(display, "ROUND_REQUESTS", facts.ROUND_REQUESTS)
    factory.github.add(4, 7)
    _other_controller(factory, timedelta(hours=1), lambda: monkeypatch.setattr(display, "ROUND_REQUESTS", 0))
    await factory.poll()
    assert factory.github.during is None and (scope, 4) not in await factory.decisions(scope)
    monkeypatch.setattr(display, "ROUND_REQUESTS", facts.ROUND_REQUESTS)
    await factory.poll(later=timedelta(hours=2))
    assert (await factory.decisions(scope))[scope, 4] is None  # asked now: main has the merge


@pytest.mark.parametrize("remaining, asks", [(500, False), (501, True)])
async def test_a_tenth_of_the_quota_is_left_to_the_poll(factory, monkeypatch, remaining, asks):
    async def read_token(scope):  # for a GitHub App this is a request too
        assert not any(db.in_transaction() for db in factory.github.sessions)
        return "own"

    monkeypatch.setattr(display, "_read_token", read_token)
    await _merged_elsewhere(factory, 7)
    scope = await factory.team()
    factory.github.add(1, 7)
    factory.github.remaining = remaining
    await factory.github.client.get_ref("Acme", "App", "main", token=None)  # the quota is known from here on

    assert bool(await factory.poll()) is asks
    assert await factory.decisions(scope) == {}


async def test_quiet_scope_asks_again_only_after_ten_minutes(factory):
    await _merged_elsewhere(factory, 7)
    scope = await factory.team()
    factory.github.add(1)
    assert await factory.poll() == []  # nothing blocks, so there is nothing to ask
    factory.github.add(2, 7)
    assert await factory.poll()
    factory.github.heads["main"] = NEXT_HEAD
    assert await factory.poll() == []
    assert await factory.poll(9 * MINUTE)
    assert await factory.decisions(scope) == {(scope, 1): None, (scope, 2): None}


async def test_failure_costs_no_reading_and_no_other_team(factory, caplog, monkeypatch):
    one, two = await factory.team("one"), await factory.team("two")
    factory.github.add(1, 3)
    read_target = display.read_target

    async def broken(db, client, scope, **options):
        if scope.id == one:
            raise RuntimeError("private text")
        return await read_target(db, client, scope, **options)

    monkeypatch.setattr(display, "read_target", broken)
    await factory.poll()

    assert await factory.decisions(one, two) == {(two, 1): WAITS}
    assert f"Display decisions unavailable for scope {one}: RuntimeError" in caplog.text
    assert "private text" not in caplog.text


async def test_test_instance_decides_without_github(factory, tmp_path):
    milestone = {"number": 7, "title": "v4.7"}
    (tmp_path / "campaign-backlog.json").write_text(json.dumps({"repositories": [
        {"owner": "Acme", "repo": "App", "available": True, "milestones": [milestone], "issues": [
            {"number": number, "title": "Seeded", "labels": [], "milestone": milestone, "blocked_by": blockers}
            for number, blockers in ((1, []), (2, [1]), (3, [7]), (7, []))]}]}))
    await _delivered(factory.store, [7])
    scope = await factory.team(branch="origin/HEAD")
    async with factory.store.begin() as db:
        await db.execute(update(GithubWorkItem).values(pr_number=None))
    await factory.item(other := scope - 1, 2)  # of a team without a campaign
    client = OfflineCampaignClient.from_seed(Settings(test_instance=True, test_instance_root=str(tmp_path)))
    reader = job_module.CampaignReadingJob(every_scope=True, clock=lambda: T1)

    await reader.poll_once(client=client, sessions=factory.store)

    assert await factory.decisions(scope, other) == {
        (scope, 1): None, (scope, 2): WAITS, (scope, 3): None, (scope, 7): None, (other, 2): WAITS}
