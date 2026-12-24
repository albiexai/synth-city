"""#2647 (SI-A14): checkin.py against the real app with sign-in required and no emergency key on the factory."""
import asyncio
import io
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.api.v1 import deps
from app.config import settings
from app.models.database import (
    AgentTeamPreset, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.models.schemas import UnansweredRequestView
from app.services import supervisor_caller
from app.services.agent_mail_service import agent_mail_service
from app.services.github_team_idle_service import github_team_idle_service
from app.services.mail_request_stall_service import mail_request_stall_service
from app.utils.peer_process import PeerPane, PeerPaneResolution
from tests import auth_clients as callers
from tests.test_auth_clients import TEAM_ID
from tests.test_auth_clients import session_maker as session_maker
from tests.test_local_terminal_tickets import served

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "supervisor"))
import checkin  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

OTHER_TEAM = 8
ACTOR_TOKEN = "synthetic-actor-token"
ENVIRONMENT_KEY = "synthetic-environment-key"
SESSION_ENV = "SYNTH_CITY_SUPERVISOR_SESSION_ID"


@pytest_asyncio.fixture
async def factory(session_maker, monkeypatch):  # noqa: F811
    """One Supervisor of one team, in a made-up pane. Yields the address and the headers of every request."""
    async with session_maker() as db:
        owner = FactoryUser(display_name="Owner", role="admin")
        db.add_all([owner, AgentTeamPreset(id=OTHER_TEAM, name="Other team", created_by="fixture")])
        await db.flush()
        actor = MailExternalActor(actor_key="fixture", display_name="Supervisor", owner_user_id=owner.id,
                                  token_hash=sha256(ACTOR_TOKEN.encode()).hexdigest(), was_bound_as_supervisor=True)
        scope = TeamGithubScope(preset_id=TEAM_ID, repo_owner="example", repo_name="test", repo_path="/fixture")
        db.add_all([actor, scope, TeamDirector(preset_id=TEAM_ID, user_id=owner.id)])
        await db.flush()
        (await db.get_one(AgentTeamPreset, TEAM_ID)).supervisor_actor_id = actor.id
        db.add(SupervisorSession(id=101, actor_id=actor.id, owner_user_id=owner.id, preset_id=TEAM_ID, scope_id=scope.id,
                                 provider="codex-cli", state="running", pane_pid=210, pane_proc_start="220",
                                 boot_id="fixture-boot"))
        await db.commit()
    pane = PeerPane(pane_pid=210, pane_proc_start="220", tmux_target="fixture:0.0", peer_pid=230)
    monkeypatch.setattr(deps, "resolve_request_pane_detailed", lambda request, *, max_parent_walk, supervisor_server:
                        PeerPaneResolution(pane, (), "fixture", max_parent_walk))
    monkeypatch.setattr(supervisor_caller, "_boot_id", lambda: "fixture-boot")
    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", AsyncMock())
    monkeypatch.setattr(github_team_idle_service, "projection", AsyncMock(return_value=[]))
    monkeypatch.setattr(mail_request_stall_service, "projection", AsyncMock(
        return_value=UnansweredRequestView(items=[], complete=True)))
    assert settings.signin_required and not settings.operator_token
    seen = []
    with callers.gated_app(session_maker) as app:
        async def recorded(scope, receive, send):
            seen.append((scope["path"], {name.decode(): value.decode() for name, value in scope["headers"]}))
            await app(scope, receive, send)

        async with served(recorded) as address:
            yield "http://" + address.replace("localhost", "127.0.0.1"), seen


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "actor.token"
    path.write_text(ACTOR_TOKEN)
    path.chmod(0o600)
    return str(path)


async def check(factory, *extra, team=TEAM_ID, env=None):
    """The exit code, and each step's level. Every run has a key in its environment, and no request may carry it."""
    base, seen = factory
    out, err = io.StringIO(), io.StringIO()
    code = await asyncio.to_thread(
        checkin.run, ["--base-url", base, "--preset", str(team), *extra],
        env={"SYNTH_CITY_OPERATOR_TOKEN": ENVIRONMENT_KEY, **(env or {})}, stdout=out, stderr=err)
    assert seen and ENVIRONMENT_KEY not in str(seen) + out.getvalue() + err.getvalue()
    levels = {}
    for line in out.getvalue().splitlines():
        head, _, rest = line.partition(": ")
        if head == "not available":
            levels[rest] = head
        elif head.split()[0] in ("ok", "attention", "error"):
            levels[head.split()[1]] = head.split()[0]
    return code, levels, out.getvalue()


def credentials(seen):
    """The credential headers of each path, by its last part."""
    names = ("authorization", "x-synth-city-supervisor-session", "x-synth-city-operator-token")
    return {path.rsplit("/", 1)[1] if path != "/health" else path: [name for name in names if name in headers]
            for path, headers in seen}


async def test_an_external_supervisor_reads_its_own_team_with_its_actor_token(factory, token_file):
    code, levels, out = await check(factory, "--supervisor-token-file", token_file)
    assert code < 2, out
    assert levels.pop("summary") in ("ok", "attention")
    assert levels == {"health": "ok", "activity": "not available", "overview": "not available", "inbox": "ok"}
    actor = ["authorization"]
    assert credentials(factory[1]) == {
        "health": [], "/health": [], "summary": actor, "activity": [], "overview": [], "supervisor-inbox": actor}


async def test_a_managed_supervisor_reads_its_own_team_from_its_pane(factory):
    code, levels, out = await check(factory, env={SESSION_ENV: "101"})
    assert code < 2, out
    assert {levels.pop("summary"), levels.pop("activity")} <= {"ok", "attention"}
    assert levels == {"health": "ok", "overview": "not available", "inbox": "ok"}
    pane = ["x-synth-city-supervisor-session"]
    assert credentials(factory[1]) == {
        "health": [], "/health": [], "summary": pane, "activity": pane, "overview": [], "supervisor-inbox": pane}


@pytest.mark.parametrize("managed", [False, True], ids=["external", "managed"])
async def test_another_team_is_refused_and_is_an_error(factory, token_file, managed):
    extra, env = ((), {SESSION_ENV: "101"}) if managed else (("--supervisor-token-file", token_file), None)
    code, levels, out = await check(factory, *extra, team=OTHER_TEAM, env=env)
    assert code == 2 and "error summary: HTTP 403" in out
    assert levels["activity"] == ("error" if managed else "not available")


async def test_the_token_file_wins_and_two_credentials_never_go_together(factory, token_file):
    code, levels, _ = await check(factory, "--supervisor-token-file", token_file, env={SESSION_ENV: "101"})
    assert code < 2 and levels["activity"] == "not available"
    assert all("x-synth-city-supervisor-session" not in headers for _, headers in factory[1])


async def test_no_authority_is_an_error_and_never_a_pass(factory):
    code, levels, out = await check(factory)
    assert code == 2
    assert levels == {"health": "ok", "summary": "error", "activity": "not available", "overview": "not available"}
    assert "--supervisor-token-file" in out.split("error summary: ")[1].splitlines()[0]
