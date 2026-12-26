"""#2837: the Plans pages never show, count or return the plans of factory-launched Supervisors."""
import json
import os
import shutil
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import (
    AgentTeamPreset, FactoryUser, MailExternalActor, SupervisorSession, TeamGithubScope,
)
from app.services.supervisor_sessions.private_folders import claude_project_folder
from tests import auth_clients

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = "/api/v1"
SECRET = "synthetic words that only the owner may read"
CODEX = "provider=codex-cli"


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory):
    """The schema, made once: each test copies the file."""
    path = tmp_path_factory.mktemp("schema") / "empty.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest_asyncio.fixture
async def factory(tmp_path, monkeypatch, empty_database):
    """Supervisor 1 has ended. Supervisor 2 is being launched, and its checkout is not recorded yet."""
    work, home = tmp_path / "work  space", tmp_path / "home"  # two spaces: a tidied path would not match
    claude, codex = home / ".claude", home / ".codex"
    for folder in (work / "repo", work / "supervisors" / "1", claude / "plans", claude / "projects", codex):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    engine = create_async_engine(f"sqlite+aiosqlite:///{shutil.copy(empty_database, tmp_path / 'plans.db')}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all([
            FactoryUser(id=1, display_name="Owner", role="member"), AgentTeamPreset(id=1, name="Team"),
            TeamGithubScope(id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path=str(work / "repo")),
            *(MailExternalActor(id=number, actor_key=f"s{number}", display_name=f"Supervisor {number}", token_hash="x")
              for number in (1, 2)),
        ])
        await db.flush()
        shared = {"owner_user_id": 1, "preset_id": 1, "scope_id": 1, "provider": "codex-cli"}
        db.add_all([
            SupervisorSession(actor_id=1, state="stopped", ended_at=datetime(2026, 12, 1), harness_session_id="first",
                              checkout_path=str(work / "supervisors" / "1"), **shared),
            SupervisorSession(actor_id=2, state="starting", **shared),
        ])
        await db.commit()

    def rollout(thread, cwd, text):
        path = codex / "sessions" / f"rollout-{thread}.jsonl"
        path.parent.mkdir(exist_ok=True)
        meta = {"id": thread} | ({} if cwd is None else {"cwd": str(cwd)})
        plan = json.dumps({"plan": [{"step": text, "status": "pending"}]})
        path.write_text("\n".join(map(json.dumps, [
            {"type": "session_meta", "payload": meta},
            {"type": "response_item", "timestamp": "2026-12-01T10:00:00Z",
             "payload": {"type": "function_call", "name": "update_plan", "arguments": plan}},
        ])) + "\n")
        return path

    def thread(name, cwd, text="common words"):
        """A Codex thread with a plan, in the state database."""
        conn = sqlite3.connect(codex / "state_5.sqlite")
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT, rollout_path TEXT, created_at INTEGER,"
                         " updated_at INTEGER, cwd TEXT, git_branch TEXT, git_sha TEXT)")
            conn.execute("INSERT INTO threads VALUES (?, ?, 1, 1, ?, NULL, NULL)",
                         (name, str(rollout(name, cwd, text)), None if cwd is None else str(cwd)))
        conn.close()

    def plan(name, text="common words"):
        (claude / "plans" / f"{name}.md").write_text(f"# {name}\n\n{text}\n")

    def transcript(directory, slug, name="session"):
        """A transcript of ``directory`` that names a plan, as Claude Code writes it."""
        path = claude / "projects" / claude_project_folder(directory) / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "slug": slug, "timestamp": "2026-12-01T10:00:00Z"}) + "\n")
        return path

    with auth_clients.gated_app(maker) as app:
        async with maker() as db, auth_clients.admin(app, db) as admin:
            async def get(path, status=200):
                response = await admin.get(API + path)
                assert response.status_code == status, response.status_code
                return response.json()

            async def listed(query=""):
                return {plan["slug"] for plan in (await get(f"/plans?{query}"))["plans"]}

            yield SimpleNamespace(maker=maker, work=work, codex=codex, claude=claude, thread=thread, rollout=rollout,
                                  plan=plan, transcript=transcript, get=get, listed=listed,
                                  ended=work / "supervisors" / "1", starting=work / "supervisors" / "2",
                                  repo=work / "repo")
    await engine.dispose()


def _one_hidden_one_visible(factory):
    factory.thread("hidden", factory.ended, f"common words {SECRET}")
    factory.thread("open", factory.repo)
    factory.plan("quiet-owl", f"common words {SECRET}")
    factory.transcript(factory.ended, "quiet-owl")
    factory.plan("open-plan")
    factory.transcript(factory.repo, "open-plan")


async def test_codex_supervisor_plan_is_not_listed(factory):
    factory.thread("ended", factory.ended)
    factory.thread("starting", factory.starting)
    factory.thread("open", factory.repo)

    assert await factory.listed(CODEX) == {"codex-open"}


async def test_search_and_counts_leave_it_out(factory):
    _one_hidden_one_visible(factory)

    for provider, visible in ((CODEX, "codex-open"), ("provider=claude-code", "open-plan")):
        found = await factory.get(f"/plans/search?q=common&{provider}")
        stats = await factory.get(f"/plans/stats?{provider}")

        assert [result["slug"] for result in found["results"]] == [visible]
        assert (await factory.get(f"/plans/search?q=owner&{provider}"))["results"] == []
        assert stats["total_plans"] == 1


async def test_direct_read_is_404_for_an_admin(factory):
    _one_hidden_one_visible(factory)

    for provider, hidden, visible in ((CODEX, "codex-hidden", "codex-open"),
                                      ("provider=claude-code", "quiet-owl", "open-plan")):
        missing = await factory.get(f"/plans/no-such-plan.md?{provider}", 404)

        assert await factory.get(f"/plans/{hidden}.md?{provider}", 404) == missing
        assert (await factory.get(f"/plans/{visible}.md?{provider}"))["plan"]["slug"] == visible


async def test_subfolder_and_symlink_of_the_checkout_are_hidden(factory):
    (factory.ended / "deep" / "er").mkdir(parents=True)
    (factory.work / "link").symlink_to(factory.ended)
    (factory.work / "link-below").symlink_to(factory.ended / "deep")
    factory.thread("below", factory.ended / "deep" / "er")
    factory.thread("link", factory.work / "link")
    factory.thread("link-below", factory.work / "link-below")
    factory.thread("neighbour", factory.work / "supervisors" / "1x")
    factory.thread("parent", factory.work)
    (factory.ended / "moved").symlink_to(factory.repo)  # a subfolder that became a link to outside
    factory.thread("moved", factory.ended / "moved")
    factory.thread("left", factory.ended / ".." / ".." / "repo")  # only its text starts with the checkout

    assert await factory.listed(CODEX) == {"codex-neighbour", "codex-parent", "codex-left"}


async def test_thread_without_cwd_is_hidden(factory):
    for name, cwd in (("none", None), ("empty", ""), ("relative", "somewhere")):
        factory.thread(name, cwd)

    assert await factory.listed(CODEX) == set()
    (factory.codex / "state_5.sqlite").unlink()  # the session files are read instead
    assert await factory.listed(CODEX) == set()
    plain = factory.work.parent / "project"  # the project filter compares the tidied path: no double space here
    for name, cwd in (("nul", "/tmp/a\0b"), ("half-emoji", "/tmp/\ud83d"), ("good", plain)):
        factory.rollout(name, cwd, "common words")  # a damaged cwd leaves out its own thread, not the list
    in_project = f"{CODEX}&project_path={plain}"
    assert await factory.listed(CODEX) == await factory.listed(in_project) == {"codex-good"}

    async with factory.maker() as db:  # a factory that never had a Supervisor hides nothing
        await db.execute(delete(SupervisorSession))
        await db.commit()
    assert await factory.listed(CODEX) == {
        "codex-none", "codex-empty", "codex-relative", "codex-nul", "codex-half-emoji", "codex-good"}
    assert await factory.listed(in_project) == {"codex-good"}


async def test_claude_plan_of_a_supervisor_is_hidden(factory):
    for slug in ("quiet-owl", "quiet-owl-agent-a1", "later-fox", "below-elk"):
        factory.plan(slug)
    factory.transcript(factory.ended, "quiet-owl")
    factory.transcript(factory.starting, "later-fox", "new/subagents/agent-a2")
    factory.transcript(factory.ended / "deep", "below-elk")
    (factory.claude / "plans" / "other-name.md").symlink_to(factory.claude / "plans" / "quiet-owl.md")

    assert await factory.listed() == set()
    await factory.get("/plans/other-name.md", 404)

    if os.geteuid() == 0:
        return  # root reads everything
    # What cannot be read may name a plan: refuse the answer instead of showing it.
    subagents = factory.transcript(factory.ended, "quiet-owl", "old/subagents/agent-a3").parent
    for unreadable in (subagents, factory.transcript(factory.ended, "quiet-owl")):
        mode = unreadable.stat().st_mode
        unreadable.chmod(0)
        try:
            await factory.get("/plans", 500)
            await factory.get("/plans/quiet-owl.md", 500)
        finally:
            unreadable.chmod(mode)


async def test_team_and_project_plans_stay_visible(factory):
    team, project = factory.work / "dispatch-1", factory.work.parent / "project"
    factory.thread("team", team)
    factory.thread("project", project)
    for slug in ("team-plan", "project-plan", "no-session", "quiet-owl", "quiet-owl-2"):
        factory.plan(slug)
    factory.transcript(team, "team-plan")
    factory.transcript(project, "project-plan")
    factory.transcript(factory.ended, "quiet-owl")
    loop = factory.work.parent / "loop"  # no spaces to tidy, so the project filter meets the loop
    loop.symlink_to(loop)  # a link to itself: nobody can tell where it leads
    factory.thread("looped", loop)
    factory.thread("below-loop", loop / "inside")
    (factory.claude / "plans" / "loop.md").symlink_to(factory.claude / "plans" / "loop.md")

    visible = {"team-plan", "project-plan", "no-session", "quiet-owl-2"}
    assert await factory.listed(CODEX) == {"codex-team", "codex-project"}
    assert await factory.listed(f"{CODEX}&project_path={project}") == {"codex-project"}
    assert await factory.listed() == visible
    assert {found["slug"] for found in (await factory.get("/plans/search?q=common"))["results"]} == visible
    assert (await factory.get("/plans/stats"))["total_plans"] == 4
    assert (await factory.get("/plans/team-plan.md"))["plan"]["slug"] == "team-plan"
    await factory.get("/plans/loop.md", 404)


async def test_ended_supervisor_stays_hidden(factory):
    _one_hidden_one_visible(factory)
    factory.ended.rmdir()

    for _ in ("gone", "now a link to itself"):
        assert await factory.listed(CODEX) == {"codex-open"}
        assert await factory.listed() == {"open-plan"}
        if not factory.ended.is_symlink():
            factory.ended.symlink_to(factory.ended)
