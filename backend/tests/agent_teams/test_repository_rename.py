"""#3267: a renamed repository takes its new name while work waits. GitHub, git and the launch are not real."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.v1 import agent_teams
from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, GithubIssueClosure, GithubMilestoneWait, GithubRepositoryName, GithubWorkItem,
    GithubWorkspace, OperationsFinding, TeamGithubScope,
)
from app.services.dependency_rules import from_json
from app.services.github_dispatch_scheduler import GithubDispatchScheduler
from app.services.repository_identity import aliases
from tests.agent_teams.test_delivery_records import JANUARY
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - the fixtures
    RESERVED, host_has_enough_memory, no_discovered_panes, reason, store, team,
)
from tests.auth_clients import director, gated_app

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

NEW = {"repo_owner": "New", "repo_name": "Name"}
IN_USE = (409, "scope_identity_in_use")


def moved_to(number, rest=""):
    return httpx.Response(301, headers={"location": f"https://api.github.com/repositories/{number}{rest}"})


def rename_on_github(github, name="New/Name"):
    """Acme/App, number 1, gets another name. From now on GitHub redirects the old one, also for its issues."""
    now = {"id": 1, "full_name": name}
    answers = {"/repos/acme/app": moved_to(1), "/repos/acme/app/issues": moved_to(1, "/issues"),
               "/repositories/1": now, f"/repos/{name.lower()}": now}

    async def answer(request):
        path = request.url.path
        if path.lower() not in answers:
            return await github._answer(request)
        github.sent.append(path)
        for part in [part for part in github.during if part in path]:
            await github.during.pop(part)()
        found = answers[path.lower()]
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    github.client._http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(answer))
    return answers


async def know(store, *names, number=1, conflict=False):  # noqa: F811
    async with store.begin() as db:
        for name in names:
            await db.merge(GithubRepositoryName(name=name, repository_id=number, conflict=conflict,
                                                checked_at=datetime.utcnow()))


@pytest_asyncio.fixture
async def renaming(team, store, monkeypatch):  # noqa: F811
    """The settings of the repository as its Director changes them. Its number is known, and one issue waits."""
    monkeypatch.setattr(agent_teams, "_sync_github_jobs", AsyncMock())
    monkeypatch.setattr(agent_teams, "github_client", team.github.client)
    await know(store, "acme/app")
    await team.add(1, issue_url="https://github.com/Acme/App/issues/1")
    with gated_app(store) as app:
        async with store() as db, director(app, db, team.ids.preset) as caller:
            async def change(**values):
                team.github.sent.clear()
                answer = await caller.patch(
                    f"/api/v1/agent-teams/github-scopes/{team.ids.scope}", json=values or NEW)
                return answer.status_code, answer.json().get("detail")

            team.rename = change
            team.on_github = rename_on_github(team.github)
            yield team


async def watched(team):  # noqa: F811
    async with team.store() as db:
        scope = await db.get(TeamGithubScope, team.ids.scope)
        return f"{scope.repo_owner}/{scope.repo_name}"


async def refused(team, **values):  # noqa: F811
    """Nothing has changed, in the scope and in what is known about the names."""
    async def names():
        async with team.store() as db:
            return set((await db.execute(select(GithubRepositoryName.name, GithubRepositoryName.repository_id))).all())

    before = await names()
    assert await team.rename(**values) == IN_USE
    return await watched(team) == "Acme/App" and await names() == before


async def test_waiting_work_keeps_its_hold_and_its_blocker(renaming):
    github, at_github = renaming.github, dict(renaming.on_github)
    renaming.on_github.clear()  # before the rename
    github.listed = {1: [github.blocker(40)]}
    held = (await renaming.poll())[1]
    assert reason(held) == "blocked"

    renaming.on_github.update(at_github)
    assert await renaming.rename() == (200, None)
    assert (await renaming.seen())[1].dependency_hold == held.dependency_hold
    assert await watched(renaming) == "New/Name" and github.sent == ["/repos/New/Name"]

    issue = {**github.issue(1, 1), "html_url": "https://github.com/New/Name/issues/1",
             "repository_url": "https://api.github.com/repos/New/Name"}
    renaming.on_github |= {
        "/repos/new/name/issues": httpx.Response(200, json=[issue]),
        "/repos/new/name/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "e" * 40}}}
    github.listed = {1: [github.blocker(40, repository="New/Name")]}
    scheduler = GithubDispatchScheduler(verification=SimpleNamespace(process_scope=AsyncMock()))
    async with renaming.store() as db:
        await scheduler.run_repo_once(db, "New", "Name", client=github.client)
    after = (await renaming.seen())[1]
    assert (after.id, after.dispatch_status, reason(after)) == (held.id, "pending", "blocked")
    assert after.dependency_checked_at > held.dependency_checked_at
    blockers = [[(result.blocker.repository, result.blocker.number)
                 for result in from_json(row.dependency_hold).results] for row in (held, after)]
    assert blockers == [[("acme/app", 40)], [("new/name", 40)]]


async def test_the_live_records_of_this_scope_move_with_the_name(renaming, store):  # noqa: F811
    done = [await renaming.add(number, dispatch_status="merged", pr_number=number + 50,
                               issue_url=f"https://github.com/acme/app/issues/{number}") for number in (2, 3)]
    async with store.begin() as db:
        other_team = AgentTeamPreset(name="Other team")
        db.add(other_team)
        await db.flush()
        other = TeamGithubScope(preset_id=other_team.id, repo_owner="Acme", repo_name="App", repo_path="/fixture")
        db.add(other)
        await db.flush()
        theirs = GithubWorkItem(scope_id=other.id, issue_number=1, issue_title="Fixture", github_updated_at=JANUARY,
                                issue_url="https://github.com/Acme/App/issues/1", dispatch_status="merged")
        db.add(theirs)
        await db.flush()
        db.add_all(GithubIssueClosure(work_item_id=item, repo_owner="Acme", repo_name="App", issue_number=number,
                                      pr_number=number + 50, completed_at=completed)
                   for item, number, completed in ((done[0], 2, None), (done[1], 3, JANUARY), (theirs.id, 1, None)))
        db.add_all(GithubMilestoneWait(scope_id=scope, issue_number=number, milestone_title="v2",
                                       github_updated_at=JANUARY, repository=repository)
                   for scope, number, repository in (
                       (renaming.ids.scope, 7, "Acme/App"), (renaming.ids.scope, 8, None), (other.id, 7, "Acme/App"),
                       (other.id, 8, None)))

    assert await renaming.rename() == (200, None)

    async with store() as db:
        closures = (await db.execute(select(GithubIssueClosure.issue_number, GithubIssueClosure.repo_owner)
                                     .order_by(GithubIssueClosure.issue_number))).all()
        waits = (await db.execute(select(GithubMilestoneWait.scope_id, GithubMilestoneWait.issue_number,
                                         GithubMilestoneWait.repository, GithubMilestoneWait.github_updated_at))).all()
        addresses = (await db.execute(select(GithubWorkItem.scope_id, GithubWorkItem.issue_url))).all()
        event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "policy_change"))
        joined = await aliases(db, "New/Name", None)
    assert closures == [(1, "Acme"), (2, "New"), (3, "Acme")]  # a finished one keeps the name of its time
    # A wait without a repository can be of an earlier one, so it goes, as it does today.
    assert set(waits) == {(renaming.ids.scope, 7, "New/Name", JANUARY), (other.id, 7, "Acme/App", JANUARY),
                          (other.id, 8, None, JANUARY)}
    assert set(addresses) == {(other.id, "https://github.com/Acme/App/issues/1")} | {
        (renaming.ids.scope, f"https://github.com/New/Name/issues/{number}") for number in (1, 2, 3)}
    assert joined.names == {"acme/app", "new/name"} and not joined.unresolved
    assert (event.before_values["repo_name"], event.after_values["repo_name"]) == ("App", "Name")


@pytest.mark.parametrize("answer", [
    pytest.param({"id": 2, "full_name": "New/Name"}, id="another-repository"),
    pytest.param(httpx.Response(404), id="not-visible"),
    pytest.param(httpx.Response(500), id="failed"),
    pytest.param(moved_to(1), id="an-old-name-too"),
])
async def test_a_name_that_github_does_not_confirm_is_refused(renaming, answer):
    renaming.on_github |= {"/repos/new/name": answer, "/repositories/1": {"id": 1, "full_name": "Newest/Name"}}
    assert await refused(renaming)
    assert renaming.github.sent[0] == "/repos/New/Name"


async def test_github_is_asked_without_a_transaction(renaming):
    connections = []

    async def during():
        connections.append(renaming.store.kw["bind"].pool.checkedout())

    renaming.github.during["/repos/New/Name"] = during
    assert await renaming.rename() == (200, None) and connections == [0]


async def test_a_lost_connection_is_no_confirmation(renaming):
    async def lost():
        raise httpx.ConnectError("private text")

    renaming.github.during["/repos/New/Name"] = lost
    assert await refused(renaming)


@pytest.mark.parametrize("name, number, conflict, asks", [
    pytest.param("acme/app", None, False, False, id="no-number"),
    pytest.param("acme/app", 1, True, False, id="old-name-in-conflict"),
    pytest.param("new/name", 1, True, True, id="new-name-in-conflict"),
    pytest.param("new/name", 2, False, True, id="new-name-of-another"),
])
async def test_what_is_known_about_the_names_can_refuse(renaming, name, number, conflict, asks):
    await know(renaming.store, name, number=number, conflict=conflict)
    assert await refused(renaming)
    assert bool(renaming.github.sent) == asks


@pytest.mark.parametrize("values", [
    *(pytest.param({"dispatch_status": status}, id=status) for status in (
        "dispatched", "verifying", "ready_for_review", "awaiting_human_review", "escalated", "failed")),
    pytest.param(RESERVED, id="prepared-start"),
])
async def test_only_waiting_work_lets_the_name_change(renaming, values):
    await renaming.add(2, **values)
    assert await refused(renaming)


@pytest.mark.parametrize("also", [{"repo_path": "/other"}, {"base_ref": "origin/next"}], ids=["path", "base"])
async def test_another_change_of_identity_stays_refused(renaming, also, monkeypatch):
    monkeypatch.setattr(agent_teams.agent_team_service, "normalize_repo_path", lambda path: (path, "app"))
    assert await refused(renaming, **NEW, **also)
    assert renaming.github.sent == []


@pytest.mark.parametrize("meanwhile", [
    "lease", "start", "conflict", "another-number", "conflict-of-the-new-name", "another-change"])
async def test_what_happens_during_the_request_is_seen(renaming, meanwhile):
    """The request runs without a transaction, so everything is read again under the writer lock."""
    async def happens():
        if meanwhile == "lease":
            await renaming.change(GithubWorkspace, renaming.ids.workspace, lease_token="lease", leased_at=JANUARY)
        elif meanwhile == "start":
            await renaming.add(2, dispatch_status="dispatched")
        elif meanwhile == "another-change":
            await renaming.change(TeamGithubScope, renaming.ids.scope, base_ref="origin/next")
        elif meanwhile == "another-number":
            await know(renaming.store, "acme/app", number=2)
        else:
            await know(renaming.store, "acme/app" if meanwhile == "conflict" else "new/name", conflict=True)

    renaming.github.during["/repos/New/Name"] = happens
    status, detail = await renaming.rename()
    assert (status, detail) == (409, {"lease": "scope_workspace_authority_in_use",
                                      "another-change": "scope_changed_during_app_lookup"}.get(meanwhile, IN_USE[1]))
    assert await watched(renaming) == "Acme/App"


async def test_a_leased_workspace_refuses(renaming):
    await renaming.change(GithubWorkspace, renaming.ids.workspace, lease_token="lease", leased_at=JANUARY,
                          leased_item_id=await renaming.add(2, dispatch_status="merged"))
    assert await refused(renaming)


async def _findings(store, kind="repository_renamed"):  # noqa: F811
    async with store() as db:
        return [(row.status, row.detail) for row in await db.scalars(
            select(OperationsFinding).where(OperationsFinding.kind == kind))]


async def test_a_redirected_list_opens_the_finding_in_the_same_poll(team, store):  # noqa: F811
    """One scope, one repository, and no reading succeeds. The name was checked a moment ago, so it is not due."""
    await know(store, "acme/app")
    rename_on_github(team.github)

    await team.poll()

    [(status, detail)] = await _findings(store)
    assert status == "open" and "Acme/App" in detail and "New/Name" in detail and "settings" in detail
    assert "Waiting work stays" in detail
    await team.poll()
    await team.poll()
    [(status, detail)] = await _findings(store, "ready_list_unreadable")
    assert status == "open" and "another name" in detail and "HTTPStatusError" not in detail


@pytest.mark.parametrize("due", [True, False])
async def test_another_failure_asks_only_for_a_name_that_is_due(team, store, due):  # noqa: F811
    if not due:
        await know(store, "acme/app")
    rename_on_github(team.github)["/repos/acme/app/issues"] = httpx.Response(500)

    await team.poll()

    assert ("/repos/acme/app" in team.github.sent) == due
    assert len(await _findings(store)) == due
