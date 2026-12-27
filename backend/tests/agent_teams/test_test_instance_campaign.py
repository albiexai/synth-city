"""Prove the seeded campaign poll has no production or network effect."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.deps import mail_session
from app.config import Settings, settings
from app.database import Base
from app.models.database import AgentTeamPreset, Campaign, CampaignUpgradeBackfill, TeamDirector, TeamGithubScope
from app.services import campaign_reading_service as readings
from app.services.agent_team_campaign_service import AgentTeamCampaignService
from app.services.factory_audit_service import context_key_for
from app.services.user_sessions import resolve_session


@asynccontextmanager
async def _fresh_db():
    """An in-memory database of its own, as the agent_teams ``db`` fixture gives each test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


def seed_backlog(tmp_path):
    data = {"repositories": [
        {"owner": "example", "repo": "readable", "available": True,
         "milestones": [{"number": 7, "title": "Release"}],
         "issues": [{"number": 1, "labels": [{"name": "area:backend"}],
                     "milestone": {"number": 7, "title": "Release"}}]},
        {"owner": "example", "repo": "unavailable", "available": False,
         "milestones": [{"number": 8, "title": "Unavailable"}], "issues": []},
    ]}
    (tmp_path / "campaign-backlog.json").write_text(json.dumps(data))
    return data


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_offline_campaign_reads_fixed_seed_without_http(tmp_path, monkeypatch):
    from app.services.github_offline import OfflineCampaignClient

    seed_backlog(tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("HTTP client opened"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("Socket opened"))
    client = OfflineCampaignClient.from_seed(Settings(test_instance=True, test_instance_root=str(tmp_path)))
    assert await client.list_milestones("example", "readable") == [{"number": 7, "title": "Release"}]
    assert (await client.get_issue("example", "readable", 1))["milestone"]["number"] == 7
    issues = await client.list_milestone_issues("example", "readable", 7)
    assert [issue["number"] for issue in issues] == [1]
    issues[0]["number"] = 999
    assert (await client.list_milestone_issues("example", "readable", 7))[0]["number"] == 1
    assert await client.list_milestone_issues("example", "readable", 8) == []
    with pytest.raises(LookupError):
        await client.list_milestones("example", "unavailable")
    with pytest.raises(LookupError):
        await client.list_milestones("other", "readable")


@pytest.mark.invariant
def test_offline_campaign_client_rejects_production(tmp_path):
    # Scenario: a production config refuses the offline client without and with a test-instance root and token; each
    # identity on its own directory and seed (was 2 parametrized cases).
    case = _case_offline_campaign_client_rejects_production
    for identity in (False, True):
        row = f"identity: {identity}"
        directory = tmp_path / f"identity-{identity}"
        directory.mkdir()
        try:
            case(directory, identity)
        except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
            error.add_note(f"case: {case.__name__}, {row}")
            raise


def _case_offline_campaign_client_rejects_production(tmp_path, identity):
    from app.services.github_offline import OfflineCampaignClient

    seed_backlog(tmp_path)
    config = Settings(test_instance=False, test_instance_root=str(tmp_path) if identity else "",
                      test_instance_token="synthetic-test-token" if identity else "")
    with pytest.raises(RuntimeError, match="test instance"):
        OfflineCampaignClient.from_seed(config)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_production_cannot_start_campaign_loop(tmp_path, monkeypatch):
    # Scenario: a production config starts no offline client and no loop, without and with a test-instance root and
    # token; each identity on its own directory and patches (was 2 parametrized cases).
    case = _case_production_cannot_start_campaign_loop
    for identity in (False, True):
        row = f"identity: {identity}"
        directory = tmp_path / f"identity-{identity}"
        directory.mkdir()
        with monkeypatch.context() as mp:
            try:
                await case(directory, mp, identity)
            except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                error.add_note(f"case: {case.__name__}, {row}")
                raise


async def _case_production_cannot_start_campaign_loop(tmp_path, monkeypatch, identity):
    from app.services.github_offline import OfflineCampaignClient
    from app.services.test_instance_campaign_service import TestInstanceCampaignPoller

    config = Settings(test_instance=False, test_instance_root=str(tmp_path) if identity else "",
                      test_instance_token="synthetic-test-token" if identity else "")
    monkeypatch.setattr(OfflineCampaignClient, "from_seed", lambda *a: pytest.fail("Offline client started"))
    monkeypatch.setattr(asyncio, "create_task", lambda *a, **k: pytest.fail("Campaign loop started"))
    poll = TestInstanceCampaignPoller(config=config, campaign=AsyncMock())
    await poll.start()
    await poll.shutdown()
    assert poll._task is None
    assert poll._client is None


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_test_poll_alone_stores_readings_and_marks_old_ones(db, tmp_path, monkeypatch):
    from app.services.test_instance_campaign_service import TestInstanceCampaignPoller

    seed_backlog(tmp_path)
    team = AgentTeamPreset(name="Readable", backlog_milestone="Release", autonomy_enabled=False)
    db.add(team)
    await db.flush()
    db.add(TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="readable",
                          repo_path=str(tmp_path), base_ref="origin/main", enabled=False))
    await db.commit()
    clock = [datetime.now(timezone.utc)]
    campaign = AgentTeamCampaignService(interval_seconds=5, wall_clock=lambda: clock[0])

    @asynccontextmanager
    async def session():
        yield db

    config = Settings(test_instance=True, test_instance_root=str(tmp_path))
    poll = TestInstanceCampaignPoller(config=config, campaign=campaign, session_factory=session)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("HTTP client opened"))
    assert (await campaign.summary(db, team.id)).backlog_state == "backlog unavailable"
    await poll.start()
    try:
        assert campaign.interval_seconds == 60
        assert (await campaign.summary(db, team.id)).not_started_count == 1
        read_at = (await campaign.summary(db, team.id)).backlog_observed_at
        for age, stale in ((180, False), (181, True)):
            clock[0] = read_at + timedelta(seconds=age)
            old = await campaign.summary(db, team.id)
            assert (old.backlog_state, old.backlog_stale) == ("available", stale)
    finally:
        await poll.shutdown()
    assert poll._task is None


@pytest.mark.asyncio
async def test_background_poll_refreshes_and_shutdown_stops_it(db, tmp_path, monkeypatch):
    from app.services.test_instance_campaign_service import TestInstanceCampaignPoller

    seed_backlog(tmp_path)
    team = AgentTeamPreset(name="Readable", backlog_milestone="Release")
    db.add(team)
    await db.flush()
    db.add(TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="readable",
                          repo_path=str(tmp_path), enabled=False))
    await db.commit()
    campaign = AsyncMock()

    @asynccontextmanager
    async def session():
        yield db

    sleeping, resume = asyncio.Event(), asyncio.Event()
    original_sleep = asyncio.sleep

    async def controlled_sleep(seconds):
        assert seconds == 5
        sleeping.set()
        await resume.wait()
        resume.clear()

    monkeypatch.setattr(asyncio, "sleep", controlled_sleep)
    poll = TestInstanceCampaignPoller(config=Settings(test_instance=True, test_instance_root=str(tmp_path)),
                                      campaign=campaign, session_factory=session)
    poll.reader = reader = AsyncMock()
    await poll.start()
    try:
        assert reader.poll_once.await_count == 1
        await sleeping.wait()
        resume.set()
        for _ in range(100):
            if reader.poll_once.await_count == 2:
                break
            await original_sleep(0.01)
        assert reader.poll_once.await_count == 2
    finally:
        await poll.shutdown()
    resume.set()
    await original_sleep(0)
    assert reader.poll_once.await_count == 2


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_test_instance_reads_offline_and_opens_no_socket(tmp_path, monkeypatch):
    """#2848: the test instance also stores a reading for every seeded scope, idle ones too, and from the seed only."""
    from app.services.test_instance_campaign_service import TestInstanceCampaignPoller

    data = seed_backlog(tmp_path)
    data["repositories"][0]["issues"].append({"number": 2, "labels": [{"name": "Launch"}]})
    for seeded in data["repositories"][0]["issues"]:
        seeded["title"] = f"Issue {seeded['number']}"  # GitHub always sends one; the upgrade reads it
    (tmp_path / "campaign-backlog.json").write_text(json.dumps(data))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'instance.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # An idle team (autonomy off, repository disabled), then one campaign by label and one whose label was renamed.
    scopes = {}
    async with sessions() as db:
        for name, selector in (("idle", None), ("label", "label:launch"), ("renamed", "label:gone")):
            team = AgentTeamPreset(name=name, backlog_milestone="Release", autonomy_enabled=False)
            db.add(team)
            await db.flush()
            scope = TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="readable",
                                    repo_path=str(tmp_path), enabled=False)
            db.add(scope)
            if selector:
                db.add(Campaign(preset_id=team.id, team_context_key=await context_key_for(db, "team", team.id),
                                selector=selector, started_at=datetime(2026, 1, 1)))
            await db.flush()
            scopes[scope.id] = name
        upgraded = AgentTeamPreset(name="upgraded", backlog_milestone="Release", autonomy_enabled=False)
        db.add(upgraded)
        await db.flush()
        scope = TeamGithubScope(preset_id=upgraded.id, repo_owner="example", repo_name="readable",
                                repo_path=str(tmp_path), enabled=False)
        db.add_all([scope, CampaignUpgradeBackfill(
            preset_id=upgraded.id, status="pending",
            team_context_key=await context_key_for(db, "team", upgraded.id))])
        await db.flush()
        scopes[scope.id] = "upgraded"
        await db.commit()
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("HTTP client opened"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("Socket opened"))
    poll = TestInstanceCampaignPoller(config=Settings(test_instance=True, test_instance_root=str(tmp_path)),
                                      campaign=AgentTeamCampaignService(), session_factory=sessions)
    try:
        await poll.start()
        await poll.shutdown()
        async with sessions() as db:
            found = await readings.load_readings(db, await readings.current_targets(db))
        stored = {scopes[scope_id]: (reading.outcome, reading.missing,
                                     reading.issues and [issue.number for issue in reading.issues])
                  for (scope_id, _), reading in found.items()}
        assert stored == {"idle": ("complete", None, [1]), "label": ("complete", None, [2]),
                          "renamed": ("not_found", "label 'gone'", None), "upgraded": ("complete", None, [1])}
        # Both consumers answer from these readings.
        service = AgentTeamCampaignService()
        async with sessions() as db:
            label_team = (await db.scalars(select(Campaign).where(Campaign.selector == "label:launch"))).one()
            summary = await service.summary(db, label_team.preset_id)
            backlog = await service.campaign_backlog(db, label_team, None)
            of_upgraded = await db.scalar(select(Campaign.selector).where(Campaign.preset_id == upgraded.id))
        assert (summary.backlog_state, summary.in_scope_count) == ("available", 1)
        assert set(backlog) == {("example/readable", 2)}
        assert of_upgraded == "milestone:Release"
    finally:
        await engine.dispose()


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_missing_seed_is_unavailable_without_network(tmp_path, monkeypatch):
    # Scenario: no seed file, then a seed that is not JSON; each on its own directory, database and patches (was 2
    # parametrized cases).
    case = _case_missing_seed_is_unavailable_without_network
    for n, (contents, named) in enumerate([(None, "missing seed"), ("invalid json", "invalid JSON seed")]):
        row = f"contents: {named}"
        directory = tmp_path / f"seed-{n}"
        directory.mkdir()
        async with _fresh_db() as db:
            with monkeypatch.context() as mp:
                try:
                    await case(db, directory, mp, contents)
                except (AssertionError, pytest.fail.Exception) as error:  # an assert or an unmet pytest.raises
                    error.add_note(f"case: {case.__name__}, {row}")
                    raise


async def _case_missing_seed_is_unavailable_without_network(db, tmp_path, monkeypatch, contents):
    from app.services.test_instance_campaign_service import TestInstanceCampaignPoller

    if contents is not None:
        (tmp_path / "campaign-backlog.json").write_text(contents)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("HTTP client opened"))
    team = AgentTeamPreset(name="Missing seed", backlog_milestone="Release")
    db.add(team)
    await db.flush()
    db.add(TeamGithubScope(preset_id=team.id, repo_owner="example", repo_name="readable",
                          repo_path=str(tmp_path), enabled=False))
    await db.commit()
    campaign = AgentTeamCampaignService()

    @asynccontextmanager
    async def session():
        yield db

    poll = TestInstanceCampaignPoller(config=Settings(test_instance=True, test_instance_root=str(tmp_path)),
                                      campaign=campaign, session_factory=session)
    await poll.start()
    await poll.shutdown()
    assert (await campaign.summary(db, team.id)).backlog_state == "backlog unavailable"


def _run_seed(tmp_path) -> tuple[Path, Path]:
    """Run the E2E seed as the instance does. Returns its root and its database."""
    repo = Path(__file__).resolve().parents[3]
    root = tmp_path / "instance"
    root.mkdir()
    home = root / "home"
    home.mkdir()
    database = root / "seed.db"
    result = subprocess.run(
        [sys.executable, str(repo / "scripts/e2e/seed.py"), "--database", str(database), "--root", str(root)],
        cwd=root, env={"PATH": os.defpath, "HOME": str(home), "PYTHONPATH": str(repo / "backend"),
                       "TEST_INSTANCE": "1", "E2E_NO_PANES": "1",
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
    )
    assert result.returncode == 0, "Synthetic seed failed"
    return root, database


@pytest.mark.asyncio
async def test_seed_creates_an_admin_and_a_member_and_stores_only_session_digests(tmp_path):
    _, database = await asyncio.to_thread(_run_seed, tmp_path)
    seed = (Path(__file__).resolve().parents[3] / "scripts/e2e/seed.py").read_text()
    sessions = {name.lower(): value for name, value in re.findall(r'^(ADMIN|MEMBER)_SESSION = "([^"]+)"$', seed, re.MULTILINE)}
    assert set(sessions) == {"admin", "member"}
    stored = b"".join(file.read_bytes() for file in database.parent.glob("seed.db*"))
    assert not [name for name, session in sessions.items() if session.encode() in stored]

    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    async with async_sessionmaker(engine)() as db:
        now = datetime.now(timezone.utc)
        people = {name: await resolve_session(db, session, now) for name, session in sessions.items()}
        assert {name: (user.github_login, user.role, user.is_bootstrap) for name, user in people.items()} == {
            "admin": ("e2e-admin", "admin", True), "member": ("e2e-member", "member", False)}
        teams = set(await db.scalars(select(AgentTeamPreset.id)))
        directed = (await db.execute(select(TeamDirector.preset_id, TeamDirector.user_id))).all()
        assert set(directed) == {(team, people["admin"].id) for team in teams}
    await engine.dispose()


@pytest.mark.asyncio
async def test_seeded_mail_agents_are_accepted_with_sign_in_required(tmp_path, monkeypatch):
    """With sign-in required a session needs the binding of its live pane, not only the pane's process."""
    root, database = await asyncio.to_thread(_run_seed, tmp_path)
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo / "scripts/e2e"))
    import scenarios
    from seed import Seeder

    # No tmux here: each pane lookup answers with a live process, this one or its parent.
    pids = {"deck-e2e-1:0.0": os.getppid(), "deck-e2e-5:0.0": os.getpid()}
    monkeypatch.setattr(scenarios, "subprocess",
                        SimpleNamespace(check_output=lambda command, **kwargs: f"{pids[command[-2]]}\n"))
    with sqlite3.connect(database) as conn:
        scenarios.bind_mail_sessions(Seeder(conn), root)
    monkeypatch.setattr(settings, "signin_required", True)
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)

    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    async with async_sessionmaker(engine)() as db:
        accepted = [await mail_session(token, db) for token in ("e2e-seed-idle-agent", "e2e-mail-leader")]
        assert [session.team_slot_id for session in accepted] == [5, 1]
    await engine.dispose()


def test_seed_keeps_live_and_deleted_duplicate_teams_and_quiet_idle(tmp_path):
    root, database = _run_seed(tmp_path)
    with sqlite3.connect(database) as conn:
        live = conn.execute("SELECT id, name FROM agent_team_presets WHERE name = 'Retired crew'").fetchall()
        assert live == [(4, "Retired crew")]
        history = conn.execute("SELECT context_snapshot FROM factory_audit_events WHERE event_kind = 'team_delete'").fetchall()
        assert any(json.loads(row[0])["original_team_id"] == 3
                   and json.loads(row[0])["team_display_name"] == "Retired crew" for row in history)
        assert conn.execute("SELECT count(*) FROM github_work_items").fetchone()[0] == 6
        assert conn.execute("SELECT backlog_milestone FROM agent_team_presets WHERE id = 2").fetchone()[0] is None
        assert conn.execute("SELECT enabled FROM team_github_scopes WHERE id = 2").fetchone()[0] == 0
        assert conn.execute("SELECT backlog_milestone FROM agent_team_presets WHERE id = 4").fetchone()[0] == "Retired site 1.0"
    data = json.loads((root / "campaign-backlog.json").read_text())
    assert [(row["repo"], row["available"]) for row in data["repositories"]] == [
        ("retired-site", True), ("sample-app", False), ("chain-shop", True), ("chain-docs", True)]
    chain = data["repositories"][2]["issues"]
    assert sum(1 for issue in chain if "milestone" in issue) == 60  # #3154: the two others hold from outside
