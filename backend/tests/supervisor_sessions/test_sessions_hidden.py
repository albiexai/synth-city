"""#2757: the Sessions pages never show, count or cache the conversations of factory-launched Supervisors."""
import json
import os
import re
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import (
    AgentTeamPreset, FactoryUser, MailExternalActor, SessionCache, SupervisorSession, TeamGithubScope,
)
from app.services.session_service import SessionService
from app.services.supervisor_sessions import reconcile
from tests import auth_clients

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

API = "/api/v1"
SECRET = "synthetic words that only the owner may read"
NOTHING = {"sessions": [], "total": 0}


def folder_name(path):
    return re.sub(r"[^A-Za-z0-9-]", "-", str(path))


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
    work, home = tmp_path / "work", tmp_path / "home"
    projects = tmp_path / "real-claude" / "projects"
    projects.mkdir(parents=True)
    home.mkdir()
    (home / ".claude").symlink_to(projects.parent)  # a linked home is fine, a linked project folder is not
    (work / "repo").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    engine = create_async_engine(f"sqlite+aiosqlite:///{shutil.copy(empty_database, tmp_path / 'sessions.db')}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all([
            FactoryUser(id=1, display_name="Owner", role="member"), AgentTeamPreset(id=1, name="Team"),
            TeamGithubScope(id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path=str(work / "repo")),
            *(MailExternalActor(id=number, actor_key=f"s{number}", display_name=f"Supervisor {number}", token_hash="x")
              for number in (1, 2)),
        ])
        await db.flush()
        shared = {"owner_user_id": 1, "preset_id": 1, "scope_id": 1, "provider": "claude-code"}
        db.add_all([
            SupervisorSession(actor_id=1, state="stopped", ended_at=datetime(2026, 12, 1), harness_session_id="first",
                              checkout_path=str(work / "supervisors" / "1"), **shared),
            SupervisorSession(actor_id=2, state="starting", **shared),
        ])
        await db.commit()

    def write(folder, session="first", text="hello"):
        (projects / folder).mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat()
        rows = [
            {"type": "user", "timestamp": stamp, "message": {"role": "user", "content": text}},
            {"type": "assistant", "timestamp": stamp, "message": {
                "role": "assistant", "model": "claude-sonnet-4-5", "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 10, "output_tokens": 1}}},
        ]
        path = projects / folder / f"{session}.jsonl"
        path.write_text("\n".join(map(json.dumps, rows)) + "\n")
        return path

    async def cached():
        async with maker() as db:
            return sorted((await db.execute(select(SessionCache.project_folder, SessionCache.session_id))).tuples())

    with auth_clients.gated_app(maker) as app:
        async with maker() as db, auth_clients.admin(app, db) as admin:
            async def get(path, status=200):
                response = await admin.get(API + path)
                assert response.status_code == status, response.text
                return response.json()

            yield SimpleNamespace(
                maker=maker, projects=projects, work=work, write=write, cached=cached, get=get, admin=admin,
                hidden=folder_name(work / "supervisors" / "1"), starting=folder_name(work / "supervisors" / "2"),
                visible=folder_name(work / "repo"))
    await engine.dispose()


async def _assert_only(factory, *folders):
    """Every answer that lists or counts has exactly one session in each of these folders."""
    projects, sessions = await factory.get("/sessions/projects"), await factory.get("/sessions")
    stats = await factory.get("/sessions/dashboard/stats")
    assert {project["folder"] for project in projects["projects"]} == set(folders)
    assert {session["project_folder"] for session in sessions["sessions"]} == set(folders)
    assert {projects["total_sessions"], sessions["total"], stats["total_sessions"]} == {len(folders)}
    assert stats["total_messages"] == 2 * len(folders)


async def test_project_is_not_listed(factory):
    for folder in (factory.hidden, factory.starting, factory.visible):
        factory.write(folder)
    await _assert_only(factory, factory.visible)
    for folder in (factory.hidden, factory.starting, "missing"):
        assert await factory.get(f"/sessions?project_folder={folder}") == NOTHING


async def test_direct_read_is_404_for_an_admin(factory):
    factory.write(factory.visible)
    assert (await factory.get(f"/sessions/{factory.visible}/first"))["session"]["total_messages"] == 2
    missing = await factory.get("/sessions/missing/first", 404)
    for folder in (factory.hidden, factory.starting):
        factory.write(folder)
        assert await factory.get(f"/sessions/{folder}/first", 404) == missing


async def test_counts_leave_it_out(factory):
    factory.write(factory.visible)
    for number in range(3):
        factory.write(factory.hidden, f"s{number}")
        async with factory.maker() as db:  # as v4.6 left it
            db.add(_row(factory.hidden, f"s{number}"))
            await db.commit()
    await factory.get("/sessions")
    stats = await factory.get("/sessions/dashboard/stats")
    assert (stats["total_sessions"], stats["sessions_today"], stats["total_messages"]) == (1, 1, 2)
    assert stats["most_active_project"] == "repo"


async def test_second_conversation_in_the_same_folder_is_hidden(factory):
    factory.write(factory.hidden, "after-clear")
    await _assert_only(factory)
    await factory.get(f"/sessions/{factory.hidden}/after-clear", 404)


def _row(folder, session):
    return SessionCache(
        session_id=session, project_folder=folder, project_name="x", summary=SECRET, modified_at=datetime.utcnow(),
        size_bytes=1, total_messages=9, total_tool_calls=0, file_hash="x")


async def test_cached_first_prompt_is_deleted(factory, monkeypatch, caplog):
    async with factory.maker() as db:
        db.add_all([_row(factory.hidden, "a"), _row(f"{factory.hidden}-tree", "b"), _row(factory.starting, "c"),
                    _row(factory.visible, "d"), _row(f"{factory.hidden}2", "e")])
        await db.commit()
    monkeypatch.setattr(reconcile, "PaneProbe", lambda: SimpleNamespace(panes=dict, boot_id=lambda: "boot"))
    async with reconcile.reconcile_supervisor_sessions(factory.maker):
        assert await factory.cached() == [(factory.visible, "d"), (f"{factory.hidden}2", "e")]
    # A clean-up that fails does not stop the controller. The log names the type only.
    monkeypatch.setattr(reconcile, "forget_cached_summaries", AsyncMock(side_effect=RuntimeError(SECRET)))
    async with reconcile.reconcile_supervisor_sessions(factory.maker):
        assert "cache clean-up failed (RuntimeError)" in caplog.text and SECRET not in caplog.text


async def test_nothing_is_cached_again(factory):
    path = factory.write(factory.hidden, text=SECRET)
    factory.write(factory.visible, "other")
    await _assert_only(factory, factory.visible)
    await factory.get(f"/sessions?project_folder={factory.hidden}")
    async with factory.maker() as db:
        service = SessionService(db)
        summary = await service._scan_summary("first", factory.hidden, path, 0, 1)
        await service.save_to_cache(summary, path)
        assert await factory.cached() == [(factory.visible, "other")]
        db.add(_row(factory.hidden, "first"))
        (await db.scalar(select(SessionCache).where(SessionCache.session_id == "other"))).total_messages = 2
        await db.flush()
        (await db.scalar(select(SessionCache).where(SessionCache.session_id == "first"))).file_hash = (
            await service.get_file_hash(path))
        assert await service.get_cached_summary("first", factory.hidden) is None


async def test_worktree_of_the_checkout_is_hidden(factory):
    checkout = factory.work / "supervisors" / "1"
    for path in (checkout / ".claude" / "worktrees" / "try", checkout / "backend", factory.work / "supervisors/2/docs"):
        factory.write(folder_name(path))
        await factory.get(f"/sessions/{folder_name(path)}/first", 404)
    await _assert_only(factory)


async def test_actor_12_is_not_hidden_by_actor_1(factory):
    other = folder_name(factory.work / "supervisors" / "12")
    factory.write(other)
    await _assert_only(factory, other)


async def test_team_workspaces_stay_visible(factory):
    folders = [folder_name(factory.work / name) for name in ("repo", "dispatch-1", "supervisors", "supervisors-notes")]
    for number, folder in enumerate(folders):
        factory.write(folder, f"s{number}")
    await _assert_only(factory, *folders)


async def test_ended_supervisor_stays_hidden(factory):
    factory.write(factory.hidden)
    checkout, elsewhere = factory.work / "supervisors" / "1", factory.work / "archive"
    elsewhere.mkdir()
    checkout.parent.mkdir()
    checkout.symlink_to(elsewhere)  # the old checkout is gone and its path leads somewhere else
    await _assert_only(factory)
    factory.write(folder_name(elsewhere))
    await _assert_only(factory)
    checkout.unlink()
    shutil.rmtree(checkout.parent)
    await factory.get(f"/sessions/{factory.hidden}/first", 404)


async def test_symlink_to_a_hidden_folder_is_404(factory):
    secret = factory.write(factory.hidden, text=SECRET)
    ordinary = factory.write(factory.visible, "own")
    (factory.projects / "to-hidden").symlink_to(factory.projects / factory.hidden)
    (factory.projects / "to-visible").symlink_to(factory.projects / factory.visible)
    (factory.projects / factory.visible / "file-link.jsonl").symlink_to(secret)
    (factory.projects / factory.visible / "own-link.jsonl").symlink_to(ordinary)
    await _assert_only(factory, factory.visible)
    for target in ("to-hidden/first", "to-visible/own", f"{factory.visible}/file-link", f"{factory.visible}/own-link"):
        await factory.get(f"/sessions/{target}", 404)
    for folder in ("to-hidden", "to-visible"):
        assert await factory.get(f"/sessions?project_folder={folder}") == NOTHING


@pytest.mark.parametrize("moment", ["before the check", "after the check"])
@pytest.mark.parametrize("swapped", ["file", "folder"])
@pytest.mark.parametrize("answer", ["/sessions", "/sessions/dashboard/stats", "detail"])
async def test_link_that_appears_after_the_listing_is_not_read(factory, monkeypatch, answer, swapped, moment):
    """The transcript was listed as an ordinary file. Then it, or its folder, becomes a link to a hidden one."""
    factory.write(factory.hidden, text=SECRET)
    path = factory.write(factory.visible)
    if answer == "/sessions/dashboard/stats":  # it scans only a cached session whose file has changed
        async with factory.maker() as db:
            db.add(_row(factory.visible, "first"))
            await db.commit()
    before = await factory.cached()
    reads = []
    for reader in ("scan_for_listing", "parse_jsonl_file"):
        async def counting(self, *args, _read=getattr(SessionService, reader)):
            reads.append(args)
            return await _read(self, *args)
        monkeypatch.setattr(SessionService, reader, counting)
    # A listing ends with the last call of _transcripts. The scan and the detail open the file after the check.
    owner, name = SessionService, "_transcripts" if moment == "before the check" else (
        "parse_jsonl_file" if answer == "detail" else "scan_for_listing")
    if answer == "detail" and moment == "before the check":
        name = "_visible_folder"
    original = getattr(owner, name)

    def swap():
        old = path if swapped == "file" else path.parent
        if not old.is_symlink():
            old.rename(factory.projects.parent / "moved")
            old.symlink_to(factory.projects / factory.hidden / ("first.jsonl" if swapped == "file" else ""))

    if name == "_transcripts":
        def replaced(folder):
            found = original(folder)
            swap()
            return found
        monkeypatch.setattr(owner, name, staticmethod(replaced))
    else:
        async def replaced(self, *args):
            swap()
            return await original(self, *args)
        monkeypatch.setattr(owner, name, replaced)

    if answer == "detail":
        await factory.get(f"/sessions/{factory.visible}/first", 404)
    elif answer == "/sessions":
        assert await factory.get(answer) == NOTHING
    else:
        stats = await factory.get(answer)
        assert (stats["total_sessions"], stats["sessions_today"], stats["total_messages"]) == (0, 0, 0)
        assert stats["most_active_project"] is None
    assert path.is_symlink() or path.parent.is_symlink()
    assert len(reads) == (moment == "after the check")  # refused by the check, or else by the open
    assert await factory.cached() == before


async def test_dot_segments_and_slashes_are_404(factory):
    factory.write(factory.hidden, text=SECRET)
    factory.write(factory.visible)
    outside = factory.projects.parent / "outside"
    outside.mkdir()
    shutil.copy(factory.projects / factory.visible / "first.jsonl", outside)
    shutil.copy(factory.projects / factory.visible / "first.jsonl", factory.projects)
    own = factory.projects / factory.visible
    for name in ("", ".", ".."):
        shutil.copy(own / "first.jsonl", own / f"{name}.jsonl")
    await _assert_only(factory, factory.visible)
    folders = (".", "..", "../outside", str(outside), f"{factory.visible}/", f"{factory.visible}/../{factory.hidden}",
               f"./{factory.visible}", "a\0b", "x" * 300)
    names = [(folder, "first") for folder in folders]
    sessions = (f"../{factory.hidden}/first", "../first", "./first", "a\0b", "x" * 300)
    names += [(factory.visible, session) for session in sessions]
    async with factory.maker() as db:
        for folder, session in names:
            with pytest.raises(FileNotFoundError):
                await SessionService(db).get_session_detail(session, folder)
            await factory.get(f"/sessions/{quote(folder, safe='')}/{quote(session, safe='')}", 404)
        for session in ("", ".", ".."):  # these files exist, but no such name can come in a path
            with pytest.raises(FileNotFoundError):
                await SessionService(db).get_session_detail(session, factory.visible)
    for folder in ("", *folders):
        assert await factory.get(f"/sessions?project_folder={quote(folder, safe='')}") == NOTHING


async def test_cached_row_is_not_served_under_another_folder(factory):
    path = factory.write(factory.visible)
    other = folder_name(factory.work / "dispatch-1")
    (factory.projects / other).mkdir()
    os.link(path, factory.projects / other / path.name)  # the same file, so the hash of the cached row fits
    for folder in (factory.visible, other, factory.visible):
        session, = (await factory.get(f"/sessions?project_folder={folder}"))["sessions"]
        assert session["project_folder"] == folder


async def test_without_a_database_nothing_is_shown(factory):
    """Nobody can tell then which folder belongs to a Supervisor."""
    factory.write(factory.visible)
    service = SessionService(None)
    assert (await service.list_projects()).projects == [] and (await service.list_sessions()).total == 0
    with pytest.raises(FileNotFoundError):
        await service.get_session_detail("first", factory.visible)


async def test_context_and_usage_answers_have_no_message_text(factory):
    """These pages keep a Supervisor's sessions, because they show numbers and names only."""
    factory.write(factory.hidden, text=SECRET)
    for path in ("/context/active", f"/context/{factory.hidden}/first", "/usage/sessions"):
        response = await factory.admin.get(API + path)
        assert response.status_code == 200 and factory.hidden in response.text, path
        assert SECRET not in response.text and "synthetic words" not in response.text, path
