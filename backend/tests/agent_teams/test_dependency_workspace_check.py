"""DP-D11 (#2701): the merges that an item waited for are in the code from which it starts.

GitHub says that the base branch has them. The workspaces are worktrees of real repositories in a temporary folder.
Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.database import GithubWorkItem, GithubWorkspace, MailMessage, OperationsFinding, TeamGithubScope
from app.services import dependency_gate, github_coordination_service
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_workspace_service import (
    GithubWorkspaceCredentialRevokeError, GithubWorkspaceService, github_workspace_service,
)
from app.services.operations_health_service import operations_health_service
from tests.agent_teams.test_delivery_records import JANUARY, _merge
from tests.agent_teams.test_dependency_poll import (  # noqa: F401 - with the fixture
    HEAD_OF_BASE, ISSUES, MARK, reason, states, team,
)
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401 - the fixtures
    host_has_enough_memory, no_discovered_panes,
)
from tests.agent_teams.test_repository_identity import store  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE, REPOSITORY = f"{ISSUES}/1", "/repos/Acme/App"
REFUSED = ("pending", "merge_not_in_base", "workspace")


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        check=True, capture_output=True, text=True).stdout.strip()


@pytest_asyncio.fixture
async def base(team, tmp_path, monkeypatch):  # noqa: F811
    """The repository of the team. Its workspace is a worktree of a clone, and issue 1 waits for issue 40."""
    origin, clone, workspace = (tmp_path / name for name in ("origin", "clone", "workspace"))
    origin.mkdir()
    git(origin, "init", "--quiet", "--initial-branch=main")

    def commit(name):
        (origin / name).write_text(name)
        git(origin, "add", name)
        git(origin, "commit", "--quiet", "-m", name)
        return git(origin, "rev-parse", "HEAD")

    def on_github(sha, branch="main"):
        """GitHub's answers: the head of the base branch now, and that it contains the merge."""
        head = git(origin, "rev-parse", branch)
        path = f"{REPOSITORY}/compare/{sha}...{head}"
        team.github.answers |= {
            HEAD_OF_BASE.replace("main", branch): {
                "ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": head}},
            path: {"url": f"https://api.github.com{path}", "base_commit": {"sha": sha},
                   "merge_base_commit": {"sha": sha}, "status": "ahead"}}

    async def deliver(sha, number=40):
        item = await team.add(number, dispatch_status="merged", pr_number=number)
        await _merge(team.store, item, number, at=JANUARY, commit=sha)
        team.github.answers[f"{REPOSITORY}/pulls/{number}"] = httpx.Response(404)  # its size, for the watcher
        on_github(sha)

    async def lease():
        async with team.store() as db:
            return await db.scalar(select(GithubWorkspace.leased_item_id))

    async def findings():
        async with team.store() as db:
            return [(row.status, row.occurrences) for row in (await db.scalars(select(OperationsFinding).where(
                OperationsFinding.kind == "dependency_base_mismatch").order_by(OperationsFinding.id))).all()]

    old = commit("old")
    git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    git(clone, "worktree", "add", "--quiet", "--detach", str(workspace), "origin/main")
    for name in ("reset_workspace", "configure_dispatch_worktree"):  # the shared fixtures replace them
        monkeypatch.setattr(github_workspace_service, name,
                            getattr(GithubWorkspaceService, name).__get__(github_workspace_service))
    monkeypatch.setattr(github_workspace_service, "_runner", github_workspace_service._run_git)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(operations_health_service, "_session", team.store)
    monkeypatch.setattr(operations_health_service, "_base_misses", {})
    monkeypatch.setattr(operations_health_service, "_base_clock", lambda: clock.now)
    await team.change(TeamGithubScope, team.ids.scope, repo_path=str(clone))
    await team.change(GithubWorkspace, team.ids.workspace, path=str(workspace))
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}
    return SimpleNamespace(origin=origin, clone=clone, workspace=workspace, old=old, commit=commit, deliver=deliver,
                           on_github=on_github, lease=lease, findings=findings, clock=clock)


async def moved_back(team, base):  # noqa: F811
    """GitHub has the merge, and the repository that the workspace fetches has it no more."""
    merge = base.commit("merge")
    await base.deliver(merge)
    git(base.origin, "reset", "--quiet", "--hard", base.old)
    return merge


async def needs_the_mark(team, base):  # noqa: F811
    """Issue 1 has no link. The issue of its mark is delivered."""
    await base.deliver(base.commit("merge"), number=5)
    team.github.answers[f"{ISSUES}/5"] = {**team.github.issue(5), "state": "closed", "state_reason": "completed"}
    team.github.listed = {1: []}


def held(row):
    return row.dispatch_status, reason(row), row.dependency_hold and row.dependency_hold["source"]


@pytest.mark.parametrize("how", ["merge", "squash", "rebase"])
async def test_merge_squash_and_rebase_are_contained(team, base, how):  # noqa: F811
    git(base.origin, "switch", "--quiet", "-c", "work")
    base.commit("work")
    git(base.origin, "switch", "--quiet", "main")
    base.commit("other")
    if how == "squash":
        git(base.origin, "merge", "--quiet", "--squash", "work")
        git(base.origin, "commit", "--quiet", "-m", "Squash")
    elif how == "rebase":
        git(base.origin, "cherry-pick", "work")
    else:
        git(base.origin, "merge", "--quiet", "--no-ff", "--no-edit", "work")
    await base.deliver(git(base.origin, "rev-parse", "HEAD"))
    base.commit("later")

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.dispatch_base_ref, row.dependency_hold) == ("dispatched", "origin/main", None)


@pytest.mark.parametrize("how", ["moved-back", "replaced"])
async def test_changed_branch_after_the_choice_does_not_start(team, base, how):  # noqa: F811
    """No brief, no attempt and no request for the check. Builder and workspace are free, and the next poll starts."""
    merge = base.commit("merge")
    await base.deliver(merge)

    async def change():
        if how == "replaced":  # a new history with the same name and the same files
            git(base.origin, "switch", "--quiet", "--orphan", "new")
            base.commit("merge")
            git(base.origin, "branch", "--quiet", "--force", "main", "new")
        else:
            git(base.origin, "reset", "--quiet", "--hard", base.old)

    team.github.during[ISSUE] = change

    row = (await team.poll())[1]

    assert held(row) == REFUSED and row.status_note == "#40 is merged, but not in main"
    assert (row.owner_slot_id, row.dispatch_nonce, row.first_brief_at, await base.lease()) == (None,) * 4
    assert team.github.sent[-2:] == [ISSUE, "/graphql"]  # the start check, and nothing after it
    async with team.store() as db:
        assert await db.scalar(select(func.count()).select_from(MailMessage)) == 0

    git(base.origin, "switch", "--quiet", "--force-create", "main", merge)

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.dependency_hold) == ("dispatched", None)


@pytest.mark.parametrize("needs_a_merge", [True, False])
async def test_renamed_default_branch_does_not_start(team, base, needs_a_merge):  # noqa: F811
    """Both names are the same commit. Without a merge to prove, the item starts as before."""
    merge = base.commit("merge")
    git(base.origin, "branch", "trunk")
    await base.deliver(merge)
    base.on_github(merge, "trunk")
    team.github.answers[REPOSITORY] = {"id": 1, "full_name": "Acme/App", "default_branch": "trunk"}
    await team.change(TeamGithubScope, team.ids.scope, base_ref="origin/HEAD")
    if not needs_a_merge:
        team.github.listed = {1: []}

    row = (await team.poll())[1]

    if needs_a_merge:
        assert held(row) == REFUSED and await base.lease() is None
    else:
        assert (row.dispatch_status, row.dispatch_base_ref) == ("dispatched", "origin/main")


async def test_base_of_a_prepared_attempt_counts(team, base):  # noqa: F811
    """The workspace has the merge, but the attempt was prepared for another branch."""
    await base.deliver(base.commit("merge"))
    git(base.workspace, "fetch", "--quiet")
    git(base.workspace, "reset", "--quiet", "--hard", "origin/main")
    await team.reserve(1)
    await team.change(GithubWorkItem, (await team.seen())[1].id, dispatch_base_ref="origin/release")

    assert held((await team.poll())[1]) == REFUSED


async def test_kept_older_workspace_is_released(team, base):  # noqa: F811
    await base.deliver(base.commit("merge"))
    await team.reserve(1)

    row = (await team.poll())[1]

    assert held(row) == REFUSED
    assert (row.owner_slot_id, row.dispatch_nonce, await base.lease()) == (None, None, None)

    row = (await team.poll())[1]

    assert row.dispatch_status == "dispatched" and await base.lease() == row.id
    assert git(base.workspace, "rev-parse", "HEAD") == git(base.origin, "rev-parse", "HEAD")


@pytest.mark.parametrize("code, sha, missing", [
    (0, "a" * 40, False), (1, "a" * 40, True), (124, "a" * 40, True), (128, "a" * 40, True), (0, "--all", True),
])
async def test_any_other_exit_is_missing(code, sha, missing):
    runner = AsyncMock(return_value=(code, ""))
    service = GithubWorkspaceService(runner=runner)

    assert await service.missing_merges(GithubWorkspace(path="/fixture"), [sha]) == ([sha] if missing else [])
    assert runner.await_count == (sha != "--all")


async def test_third_failure_waits_and_opens_one_finding(team, base):  # noqa: F811
    merge = await moved_back(team, base)
    seen = []
    for _ in range(4):
        rows = await team.poll()
        seen.append((held(rows[1]), ISSUE in team.github.sent, await base.findings()))
    waiting = ("pending", "merge_not_in_base", "poll")
    assert seen == [(REFUSED, True, []), (REFUSED, True, []), (REFUSED, True, [("open", 1)]),
                    (waiting, False, [("open", 1)])]
    async with team.store() as db:
        detail = await db.scalar(select(OperationsFinding.detail))
    assert "Issue #1 " in detail and merge in detail

    base.clock.now = 599
    assert held((await team.poll())[1]) == waiting
    base.clock.now = 600
    assert held((await team.poll())[1]) == REFUSED and await base.findings() == [("open", 2)]
    assert held((await team.poll())[1]) == waiting

    git(base.origin, "reset", "--quiet", "--hard", merge)
    base.clock.now = 1200
    assert states(await team.poll())[1] == "dispatched" and await base.findings() == [("resolved", 2)]


@pytest.mark.parametrize("change", ["removed-link", "new-head", "withdrawn", "restart", "unread"])
async def test_changed_requirement_ends_the_wait_at_once(team, base, change):  # noqa: F811
    """After a restart the item is tried again, and its finding stays. A failed reading changes nothing."""
    merge = await moved_back(team, base)
    for _ in range(3):
        await team.poll()
    if change == "removed-link":
        team.github.listed = {1: []}
    elif change == "new-head":
        git(base.origin, "reset", "--quiet", "--hard", merge)
        base.commit("later")
        base.on_github(merge)
    elif change == "withdrawn":
        team.github.listed, team.github.answers[ISSUE] = {}, team.github.issue(1, labels=())
    elif change == "restart":
        operations_health_service._base_misses.clear()
    else:
        team.github.answers[HEAD_OF_BASE] = {}

    row = (await team.poll())[1]

    assert (row.dispatch_status, reason(row)) == {
        "removed-link": ("dispatched", None), "new-head": ("dispatched", None),
        "withdrawn": ("cancelled", "merge_not_in_base"), "restart": ("pending", "merge_not_in_base"), "unread": ("pending", "merge_unproven")}[change]
    assert await base.findings() == [("open" if change in ("restart", "unread") else "resolved", 1)]


@pytest.mark.parametrize("started", [True, False])
async def test_branch_moved_back_with_an_older_prepared_workspace_and_a_mark(team, base, started):  # noqa: F811
    """After the third failure the poll holds. A started item also keeps its attempt and lease."""
    await team.reserve(1)
    item = (await team.seen())[1]
    await team.change(GithubWorkItem, item.id, first_brief_at=JANUARY if started else None, attention_disposition=MARK)
    await needs_the_mark(team, base)
    if not started:
        git(base.origin, "reset", "--quiet", "--hard", base.old)

    for source in ["workspace"] * 3 + ["poll"]:
        row = (await team.poll())[1]

        assert held(row) == ("pending", "merge_not_in_base", source)
        assert row.attention_disposition == MARK
        assert (row.dispatch_nonce, row.owner_slot_id, await base.lease()) == (
            ("nonce", team.ids.builder, item.id) if started else (None, None, None))
    for answer, status in ((httpx.Response(502), "open"), (
            {**team.github.issue(5), "state_reason": "reopened"}, "resolved")):
        team.github.answers[f"{ISSUES}/5"] = answer  # unread: nobody knows; reopened: no merge is needed
        await team.poll()
        assert await base.findings() == [(status, 1)]


async def test_mark_that_changed_during_the_check_stays(team, base):  # noqa: F811
    """The claim refuses a mark that nobody has checked, and leaves it as it is."""
    item, newer = await team.add(1, attention_disposition=MARK), {**MARK, "audit_event_id": 8}
    await needs_the_mark(team, base)
    team.github.during[f"{ISSUES}/5"] = lambda: team.change(GithubWorkItem, item, attention_disposition=newer)

    row = (await team.poll())[1]

    assert (row.dispatch_status, row.attention_disposition, await base.lease()) == ("pending", newer, None)


async def test_mark_that_came_with_a_failed_read_stays(team, base, monkeypatch):  # noqa: F811
    """A started item starts also when its links cannot be judged. The rollback loads the new mark, which nobody judged."""
    await needs_the_mark(team, base)
    team.github.listed = {1: [team.blocker(40, "CLOSED", "COMPLETED")]}
    item, load_facts = await team.add(1, first_brief_at=JANUARY), dependency_gate.load_facts

    async def fails_in_the_start_check(*args):
        if ISSUE not in team.github.sent:
            return await load_facts(*args)
        await team.change(GithubWorkItem, item, attention_disposition=MARK)
        raise RuntimeError("fixture")

    monkeypatch.setattr(dependency_gate, "load_facts", fails_in_the_start_check)

    row = (await team.poll())[1]

    assert ISSUE in team.github.sent
    assert (row.dispatch_status, row.attention_disposition, await base.lease()) == ("pending", MARK, None)


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("scope", ["same-scope", "changed-scope"])
@pytest.mark.parametrize("release", ["works", "fails", "operator-hold"])
async def test_refusal_keeps_the_mark_and_a_reserved_builder(team, base, monkeypatch, release, scope, started):  # noqa: F811
    """While the workspace is reserved, the builder is busy. Nothing about the old branch is stored after a change."""
    service, changed = github_workspace_service, scope == "changed-scope"
    look, revoke = service.missing_merges, AsyncMock()
    if release == "fails":
        revoke.side_effect = GithubWorkspaceCredentialRevokeError("Unable to revoke the credential")

    async def missing_merges(_workspace, shas):
        if changed:
            await team.change(TeamGithubScope, team.ids.scope, base_ref="origin/other")
        if release == "operator-hold":
            monkeypatch.setattr(github_coordination_service, "hold_code", lambda: "operator_hold")
        return list(shas)

    monkeypatch.setattr(service, "missing_merges", missing_merges)
    monkeypatch.setattr(service, "revoke_push_token", revoke)
    item = await team.add(1, attention_disposition=MARK, first_brief_at=JANUARY if started else None)
    await needs_the_mark(team, base)
    git(base.origin, "branch", "other")
    base.on_github(git(base.origin, "rev-parse", "other"), "other")

    row = (await team.poll())[1]

    kept = started or release != "works"
    unknown = ("pending", "links_unread", "workspace") if kept else ("pending", None, None)
    assert held(row) == (unknown if changed else REFUSED)
    assert row.attention_disposition == MARK and row.dispatch_nonce is None
    assert row.pending_reason == ("workspace_not_released" if kept and not started else None)
    assert (row.owner_slot_id, await base.lease()) == ((team.ids.builder, item) if kept else (None, None))
    assert revoke.await_count == (not started and release != "operator-hold")
    if changed and kept:
        assert row.dependency_hold["target"]["branch"] == "origin/other" and not row.dependency_hold["results"]
        assert "main" not in f"{row.status_note} {row.dependency_hold['status_note']}"
    async with team.store() as db:
        assert await github_dispatch_service.slot_is_busy(db, team.ids.builder) == kept
        assert await github_dispatch_service.scope_active_count(db, team.ids.scope) == kept

    revoke.side_effect = None
    monkeypatch.setattr(github_coordination_service, "hold_code", lambda: None)
    monkeypatch.setattr(service, "missing_merges", look)
    if kept and not started:
        row = (await team.poll())[1]
        assert (row.owner_slot_id, await base.lease(), row.attention_disposition) == (None, None, MARK)
    row = (await team.poll())[1]

    assert (row.dispatch_status, row.dependency_hold, row.attention_disposition) == ("dispatched", None, None)
    assert row.dispatch_base_ref == ("origin/other" if changed else "origin/main")


async def test_held_start_without_a_workspace_leaves_the_builder_free(team):  # noqa: F811
    item = await team.add(1, first_brief_at=JANUARY, owner_slot_id=team.ids.builder, dependency_hold={"source": "poll"})
    async with team.store() as db:
        assert not await github_dispatch_service.slot_is_busy(db, team.ids.builder)
    await team.change(GithubWorkspace, team.ids.workspace, leased_at=JANUARY, lease_token="lease", leased_item_id=item)
    async with team.store() as db:
        assert await github_dispatch_service.slot_is_busy(db, team.ids.builder)


async def test_failed_release_keeps_the_builder_until_it_works(team, base, monkeypatch):  # noqa: F811
    """The item has no attempt yet. Only its hold shows that the workspace is still taken."""
    await moved_back(team, base)
    team.github.listed[2] = []
    revoke = AsyncMock(side_effect=GithubWorkspaceCredentialRevokeError("Unable to revoke the credential"))
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)

    for _ in range(2):
        rows = await team.poll()

        assert held(rows[1]) == REFUSED and rows[1].pending_reason == "workspace_not_released"
        assert (rows[1].dispatch_nonce, rows[1].owner_slot_id) == (None, team.ids.builder)
        assert rows[2].pending_reason == "queued_slot_busy" and await base.lease() == rows[1].id
        async with team.store() as db:
            assert await github_dispatch_service.scope_active_count(db, team.ids.scope) == 1

    revoke.side_effect = None
    rows = await team.poll()

    assert states(rows) == {40: "merged", 1: "pending", 2: "dispatched"} and rows[1].owner_slot_id is None


async def test_without_a_gate_a_failed_release_leaves_the_builder_free(team, base, monkeypatch):  # noqa: F811
    """As before: the next item gets the builder, and finds no workspace."""
    monkeypatch.setattr(github_workspace_service, "revoke_push_token", AsyncMock(
        side_effect=GithubWorkspaceCredentialRevokeError("Unable to revoke the credential")))
    item = await team.add(1, owner_slot_id=team.ids.builder, pending_reason="workspace_not_released")
    await team.change(GithubWorkspace, team.ids.workspace, leased_at=JANUARY, lease_token="lease", leased_item_id=item)
    team.github.listed = {1: [], 2: []}

    rows = await team.poll(gate=None)

    assert (rows[1].pending_reason, rows[2].pending_reason) == ("workspace_not_released", "queued_no_workspace")
