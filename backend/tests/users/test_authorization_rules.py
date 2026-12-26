"""The rule of every route of the running app, as one line each in ``route_rules.json`` (#2652, SI-C0b).

A route that is new, removed or decided by another rule fails here, so its line is visible in the PR. A line reads:

* a write, or a route of ``ROUTE_AUTHORITY``: the holder, then the targets,
        the confirmation and each flag that is set;
* a read of ``READ_AUTHORITY``: ``read=`` and its class, then the teams and the Supervisor grant that it checks;
* ``inline``: the route decides in its own code. ``case=`` names the test file that calls it with a refused caller,
  relative to ``backend/``, or ``none-yet``. A person writes this part; the app cannot show it.

Routes with the same rule form one group: the holder, the kind of target, the confirmation and the ``allow_`` flags.
One route of each group is really called (#2843): by the least caller that passes, and by the nearest ones that are
refused, which leaves every table as it was. An ``inline`` route has its own case in the file that its line names.

A passing answer that is not a success is the handler's own, given after the rule let the caller in: the fixture does
not build the state that the handler also needs. No guard answers with such a code.
"""
import asyncio
import json
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.routing import Route

from app.api.v1 import deps, installation, read_authority
from app.api.v1.agent_bridge import router as bridge
from app.api.v1.route_authority import ROUTE_AUTHORITY, iter_route_contexts
from app.config import settings
from app.main import app
from app.models.database import (
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, Base, Campaign, CampaignDesignFinding, CampaignDesignReview,
    FactoryContextKey, FactoryUser, GithubWorkItem, GithubWorkspace, MailExternalActor, MailTeamMember,
    SupervisorSession, TeamDirector, TeamGithubScope,
)
from app.services import supervisor_caller
from app.services.agent_bridge import terminal_access
from app.services.agent_mail_service import agent_mail_service
from app.services.instance_identity import install_factory_instance
from app.utils import peer_process
from app.utils.peer_process import PeerPane, PeerPaneResolution
from tests import auth_clients as callers

pytestmark = pytest.mark.invariant

BACKEND = Path(__file__).resolve().parents[2]
RULES = Path(__file__).with_name("route_rules.json")
_CASE = re.compile(r" case=(\S+)$")


def _targets(targets) -> str:
    return ",".join(f"{kind}:{parameter}" for kind, parameter in targets)


def _running_routes() -> set[tuple[str, str]]:
    found = set()
    for route in iter_route_contexts(app.routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, APIWebSocketRoute):
            found.add(("WEBSOCKET", route.path_format))
        elif isinstance(original, (APIRoute, Route)):
            found.update((method, route.path_format) for method in route.methods)
    # An installed frontend bundle mounts over the API root, so name it on every host.
    return found | {("GET", "/")}


def _write_rule(authority) -> str:
    words = [authority.holder]
    if authority.targets:
        words.append(f"targets={_targets(authority.targets)}")
    if authority.confirm:
        words.append(f"confirm={authority.confirm}")
    words += [flag for flag in ("allow_admin_without_directorship", "allow_user_session", "allow_mail_session")
              if getattr(authority, flag)]
    if authority.refusal_audit:
        words.append(f"refusal_audit={authority.refusal_audit}")
    if authority.inline:
        words.append("inline")
    return " ".join(words)


def _read_rule(method: str, path: str) -> str:
    holder = read_authority.READ_AUTHORITY[(method, path)]
    words = [f"read={holder}"]
    if holder == "admin_or_team_director":
        words.append(f"targets={_targets(read_authority._DIRECTOR_READ_TARGETS[path.removeprefix(settings.api_v1_prefix)])}")
    if holder == "agent_or_user" and path in read_authority._MOUNTED_SHIM_TARGETS:
        words.append(f"agent_teams={_targets(read_authority._MOUNTED_SHIM_TARGETS[path]) or 'own'}")
    if path in read_authority._EXTERNAL_ACTOR_READS:
        words.append("external_actor")
    grant = read_authority.SUPERVISOR_READS.get((method, path))
    if grant is not None:
        words.append(f"supervisor={grant if grant == 'filter' else _targets(grant) or 'any'}")
    return " ".join(words)


def _rule(method: str, path: str) -> str:
    if (method, path) in ROUTE_AUTHORITY:
        return _write_rule(ROUTE_AUTHORITY[(method, path)])
    if (method, path) in read_authority.READ_AUTHORITY:
        return _read_rule(method, path)
    return "NO RULE"


def _mapped() -> dict[str, str]:
    return json.loads(RULES.read_text())


def test_the_route_rules_match_the_running_app():
    actual = {f"{method} {path}": _rule(method, path) for method, path in _running_routes()}
    assert {route: _CASE.sub("", line) for route, line in _mapped().items()} == actual


def test_each_inline_route_names_its_case():
    for route, line in _mapped().items():
        case = _CASE.search(line)
        assert bool(case) == (" inline" in line), route
        if case and case[1] != "none-yet":
            assert (BACKEND / case[1]).is_file(), route


API = settings.api_v1_prefix
TEAM, OTHER = 1, 2
SLOT, OTHER_SLOT = 41, 42
IDS = {"preset_id": TEAM, "scope_id": 11, "item_id": 21, "work_item_id": 21, "workspace_id": 31, "campaign_id": 51,
       "finding_id": 71, "slot_id": SLOT, "request_id": 999, "pull_number": 5, "issue_number": 1,
        "target": "deck:0.0",
       "attachment_id": 1,
       "user_id": 900, "member_id": 81, "action_id": "refresh_checks"}


async def _seed(db):
    now = datetime.now(timezone.utc)
    db.add_all([AgentTeamPreset(id=team, name=f"Team {team}", autonomy_enabled=False) for team in (TEAM, OTHER)])
    await db.flush()
    db.add_all([
        *(TeamGithubScope(id=scope, preset_id=team, repo_owner="fixture", repo_name=name,
        repo_path=f"/fixture/{name}")
          for scope, team, name in ((11, TEAM, "a"), (12, OTHER, "b"))),
        *(AgentTeamSlot(id=slot, preset_id=team, display_name=f"Slot {slot}", provider="codex-cli",
                        repo_id=f"fixture-{slot}", repo_path="/fixture/a", repo_name="a")
          for slot, team in ((SLOT, TEAM), (OTHER_SLOT, OTHER))),
        FactoryContextKey(key_kind="team", numeric_id=TEAM, context_key="team-a"),
        Campaign(id=51, preset_id=TEAM, team_context_key="team-a", selector="milestone:a", started_at=now),
        FactoryUser(id=900, github_login="spare", display_name="Spare", role="member"),
        AgentPaneBinding(preset_id=TEAM, pane_pid=100, pane_proc_start="10", tmux_target="deck:0.0"),
        MailTeamMember(id=81, identity_key="member-81", display_name="Member", repo_path="/fixture/a",
                       repo_id="fixture", repo_name="a", team_preset_id=TEAM),
    ])
    await db.flush()
    db.add_all([
        GithubWorkItem(id=21, scope_id=11, issue_number=1, issue_title="Fixture",
                       issue_url="https://github.com/fixture/a/issues/1", github_updated_at=now),
        GithubWorkspace(id=31, scope_id=11, path="/fixture/a"),
        CampaignDesignReview(id=61, campaign_id=51, scope_id=11, scope_context_key="scope-a", repo_owner="fixture",
                             repo_name="a", source_issue_number=1, feature_digest="fixture", reference={},
                             deliveries=[], integration_ref="fixture", preview={}),
    ])
    await db.flush()
    db.add(CampaignDesignFinding(id=71, review_id=61, position=1, element="Fixture", kind="differs", severity="low",
                                 detail="Fixture", marker="fixture", publication="pending"))


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """One database with two teams, built once. Each world is a copy of it."""
    database = tmp_path_factory.mktemp("rules") / "seeded.db"

    async def build():
        engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await install_factory_instance(connection)
        async with async_sessionmaker(engine).begin() as db:
            await _seed(db)
        await engine.dispose()

    asyncio.run(build())
    return database


@asynccontextmanager
async def _world(database, monkeypatch):
    """A fresh copy of the database behind the real app. No call of it reaches tmux or GitHub."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(peer_process, "_run_tmux", lambda *_: "$1\tdeck\t0.0\t%1\t100\t0\n")
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda _: (1, "10"))
    # A pane of an ordinary tmux session, so the Supervisor fence of the terminal routes lets it by.
    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda _: "deck")
    monkeypatch.setattr(agent_mail_service, "sync_observed_sessions", AsyncMock())
    no_network = AsyncMock(side_effect=AssertionError("A rule test reached for the network."))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    try:
        with callers.gated_app(maker) as gated:
            yield gated, maker
    finally:
        await engine.dispose()


async def _bind_supervisor(db):
    db.add(FactoryUser(id=9001, display_name="Owner", role="admin"))
    await db.flush()
    db.add_all([MailExternalActor(id=902, actor_key="fixture", display_name="Supervisor", token_hash="fixture",
                                  owner_user_id=9001, was_bound_as_supervisor=True),
                TeamDirector(preset_id=OTHER, user_id=9001)])
    await db.flush()
    (await db.get(AgentTeamPreset, OTHER)).supervisor_actor_id = 902
    db.add(SupervisorSession(id=903, actor_id=902, owner_user_id=9001, preset_id=OTHER, scope_id=12,
                             provider="codex-cli", state="running", pane_pid=210, pane_proc_start="220",
                             boot_id="fixture-boot"))


@asynccontextmanager
async def _supervisor_of_the_other_team(gated, db, monkeypatch):
    """A managed Supervisor that acts for the other team only, sent by its own pane."""
    if await db.get(SupervisorSession, 903) is None:
        await _bind_supervisor(db)
    await db.commit()
    pane = PeerPane(pane_pid=210, pane_proc_start="220", tmux_target="fixture:0.0", peer_pid=230)
    await db.flush()
    monkeypatch.setattr(deps, "resolve_request_pane_detailed",
                        lambda request, **_: PeerPaneResolution(pane, (), "fixture", 16))
    monkeypatch.setattr(supervisor_caller, "_boot_id", lambda: "fixture-boot")
    async with AsyncClient(transport=ASGITransport(app=gated), base_url="http://127.0.0.1:8000",
                           headers={supervisor_caller.SESSION_HEADER: "903"}) as caller:
        yield caller


CALLERS = {
    "nobody": lambda gated, db, _: callers.anonymous(gated),
    "member": lambda gated, db, _: callers.member(gated, db),
    "director": lambda gated, db, _: callers.director(gated, db, TEAM),
    "other_director": lambda gated, db, _: callers.director(gated, db, OTHER),
    "admin": lambda gated, db, _: callers.admin(gated, db),
    "agent": lambda gated, db, _: callers.agent(gated, db, slot_id=SLOT),
    "other_agent": lambda gated, db, _: callers.agent(gated, db, slot_id=OTHER_SLOT),
    "other_supervisor": _supervisor_of_the_other_team,
}

NOBODY = (401, "signin_required")
NO_MAIL = (401, "session_token_required")
ADMIN_ONLY = (403, "admin_required")
NOT_DIRECTOR = (403, "not_team_director")
NOT_MEMBER = (403, "not_team_member")
NOT_ACTING = (403, "supervisor_team_not_acting")
UNCONFIRMED = (400, "director_confirmation_required")
OK = (200, None)

# "unconfirmed" is the least caller of the case, without its confirmation.
FOR_ADMIN = {"nobody": NOBODY, "director": ADMIN_ONLY}
FOR_TEAM = {"nobody": NOBODY, "other_director": NOT_DIRECTOR, "admin": NOT_DIRECTOR}
FOR_TEAM_READ = {"nobody": NOBODY, "member": NOT_DIRECTOR, "other_director": NOT_DIRECTOR}
FOR_AGENT = {"nobody": NO_MAIL, "admin": NO_MAIL}
FOR_SHIM = {"nobody": NOBODY, "other_agent": NOT_MEMBER}


class Case(NamedTuple):
    route: str
    passes: dict  # caller -> (status, code)
    refused: dict  # caller -> (status, code)
    body: dict | None = None
    query: dict | None = None
    ids: dict = {}
    stubs: tuple = ()  # (object, name, replacement): what a passing call must not really run
    writes: frozenset = frozenset()  # tables that a refusal of this route records in, by design
    ticket: str | None = None  # the caller who fetches the attachment ticket that the passing call sends


def _case(route, caller, refused, body=None, answer=OK, also=(), agent=None, **extra):
    """``caller`` and ``also`` pass with ``answer``. ``agent`` is what an agent gets past the rule."""
    passes = {caller: answer, **{name: answer for name in also}, **({"agent": agent} if agent else {})}
    return Case(route, passes, refused, body, **extra)


TEAMS = "/agent-teams"
ITEM = f"{TEAMS}/presets/{{preset_id}}/work-items/{{item_id}}"
CAMPAIGN = f"{TEAMS}/campaigns/{{campaign_id}}"
PANE = "/agent-bridge/sessions/{target}"
CASES = {
    "open": _case("GET /auth/status", "nobody", {}),
    "any_user": _case(f"POST {TEAMS}/presets", "member", {"nobody": NOBODY}, {"name": "Third"}),
    "any_user preset": _case(f"POST {TEAMS}/presets/{{preset_id}}/duplicate", "member", {"nobody": NOBODY}, {}),
    "admin": _case("PATCH /users/{user_id}", "admin", FOR_ADMIN, {"display_name": "Renamed"}),
    "admin confirm": _case(
        "POST /installation/fixes/{action_id}", "admin", {**FOR_ADMIN, "unconfirmed": UNCONFIRMED},
        {"confirm": "FIX"},
        stubs=((installation, "refresh_installation_checks", AsyncMock(return_value={})),)),
    "admin pane": _case(f"DELETE {PANE}", "admin", FOR_ADMIN,
                        stubs=((bridge, "kill_session", lambda **_: {"killed": True}),)),
    "admin pane allow_mail_session": _case(
        f"POST {PANE}/attachments/{{attachment_id}}/paste", "agent", FOR_ADMIN, {}, ticket="admin",
        answer=(403, "attachment_target_not_owned")),
    "admin preset": _case(f"DELETE {TEAMS}/presets/{{preset_id}}", "admin",
                          {"nobody": NOBODY, "other_director": ADMIN_ONLY}, ids={"preset_id": OTHER},
        answer=(204, None)),
    "admin preset+work_item": _case(f"POST {ITEM}/resume-observation", "admin", FOR_ADMIN,
                                    {"pause_id": 1, "reason": "Fixture"},
        answer=(409, "observation_pause_not_found")),
    "agent": _case("POST /agent-mail/agent/close", "agent", FOR_AGENT),
    "agent scope": _case(f"POST {TEAMS}/github-pull-summaries/{{scope_id}}/{{pull_number}}/publish", "agent",
                         FOR_AGENT, answer=(409, "leader_unavailable")),
    "agent work_item": _case(f"POST {TEAMS}/github-work-items/{{item_id}}/claim-continuation", "agent", FOR_AGENT,
                             answer=(403, "not_item_owner")),
    "agent_or_team_director": _case(
        "POST /agent-bridge/sessions", "admin", {"nobody": NOBODY, "director": NOT_DIRECTOR},
        {"provider": "codex-cli", "directory": "/fixture/a", "mode": "plain"},
        stubs=((bridge, "spawn_session", lambda *_: {"started": True}),),
        agent=(403, "operator_spawn_override_required")),
    "agent_or_team_director member": _case(
        "POST /agent-mail/members/{member_id}/queue-inbox-check", "director",
        {**FOR_TEAM, "nobody": (401, "wake_auth_required")}, {}, answer=(409, "inbox_empty"),
        writes=frozenset({"mail_wake_attempts"}), agent=(403, "wake_member_forbidden")),
    "agent_or_team_director preset": _case(f"POST {TEAMS}/presets/{{preset_id}}/plan-launch", "director",
        FOR_TEAM, {}, agent=OK),
    "agent_or_team_director scope+work_item": _case(
        f"PUT {TEAMS}/github-scopes/{{scope_id}}/work-items/{{work_item_id}}/disposition", "director",
        {**FOR_TEAM, "other_supervisor": NOT_ACTING}, {"kind": "waiting", "dependency_issue_number": 2,
        "reason": "Fixture"}, answer=(409, "use_blocked_by_link"), agent=(409, "leader_unavailable")),
    "agent_or_team_director work_item": _case(f"POST {TEAMS}/github-work-items/{{work_item_id}}/retry", "director",
                                              {**FOR_TEAM, "other_supervisor": NOT_ACTING}, {},
                                              answer=(409, "not_escalated"), agent=(403, "current_leader_required")),
    "team_director campaign": _case(f"POST {CAMPAIGN}/snapshot/recompute", "director", FOR_TEAM,
        answer=(409, "campaign_snapshot_not_frozen")),
    "team_director campaign confirm": _case(
        f"PATCH {CAMPAIGN}/selector", "director", {**FOR_TEAM, "unconfirmed": UNCONFIRMED},
        {"confirm": "CORRECT", "selector": "milestone:b", "expected_selector": "milestone:a"}),
    "team_director campaign+scope": _case(
        f"POST {CAMPAIGN}/design-delivery/{{scope_id}}/{{issue_number}}/accept", "director", FOR_TEAM,
        {"reason": "Fixture", "feature_digest": "0" * 64}, answer=(409, "design_review_context_changed")),
    "team_director design_finding": _case(f"POST {TEAMS}/campaign-design-findings/{{finding_id}}/accept", "director",
                                          FOR_TEAM, {"reason": "Fixture"},
        answer=(409, "design_review_context_changed")),
    "team_director preset": _case(f"PATCH {TEAMS}/presets/{{preset_id}}", "director", FOR_TEAM,
                                  {"description": "Changed"}),
    "team_director preset allow_admin_without_directorship": _case(
        f"POST {TEAMS}/presets/{{preset_id}}/directors", "director",
        {"nobody": NOBODY, "other_director": NOT_DIRECTOR}, {"user_id": 900}, answer=(201, None), also=("admin",)),
    "team_director preset confirm": _case(f"POST {TEAMS}/{{preset_id}}/campaign", "director",
                                          {**FOR_TEAM, "unconfirmed": UNCONFIRMED},
                                          {"confirm": "START", "selector": "milestone:b"},
        answer=(409, "campaign_already_active")),
    "team_director preset+work_item": _case(f"POST {ITEM}/resume-attempt", "director", FOR_TEAM,
        {"resume": True}, answer=(409, "not_a_resumable_attempt")),
    "team_director preset+work_item allow_admin_without_directorship": _case(
        f"POST {ITEM}/end-stopped", "director",
        {"nobody": NOBODY, "other_director": NOT_DIRECTOR, "other_supervisor": NOT_ACTING},
        {"operation_id": "fixture", "expected_dispatch_generation": "0" * 64, "expected_scope_revision": 0,
         "outcome": "deferred", "reason": "Fixture", "target_milestone": "v4.8"}, also=("admin",),
        answer=(409, "end_stopped_item_context_changed")),
    "team_director scope": _case(f"PATCH {TEAMS}/github-scopes/{{scope_id}}", "director", FOR_TEAM, {}),
    "team_director scope+workspace": _case(
        f"POST {TEAMS}/github-scopes/{{scope_id}}/workspaces/{{workspace_id}}/reprobe", "director", FOR_TEAM,
        answer=(409, "workspace_reset_failed")),
    "team_director slot": _case(f"PATCH {TEAMS}/slots/{{slot_id}}", "director", FOR_TEAM,
        {"display_name": "Renamed"}),
    "team_director work_item": _case(f"PUT {TEAMS}/github-work-items/{{work_item_id}}/difficulty", "director",
                                     FOR_TEAM, {"difficulty": "low"}, answer=(409, "autonomy_off")),
    "settings": _case("POST /permissions", "admin", FOR_ADMIN, {"type": "allow", "pattern": "Read(*)",
        "scope": "user"},
                      answer=(201, None)),
    "settings allow_user_session": _case("POST /external/agent-mail/actors", "member", {"nobody": NOBODY},
                                         {"actor_key": "fixture-new", "display_name": "Fixture"}),
    "read=public": _case("GET /health", "nobody", {}),
    "read=ticket": _case(f"GET {PANE}/attachments", "nobody",
                         {"unticketed": (401, "Invalid or expired token"),
                          "member": (401, "Invalid or expired token")}, ticket="admin"),
    "read=user": _case("GET /users", "member", {"nobody": NOBODY, "agent": NOBODY}),
    "read=admin": _case("GET /users/history", "admin", {**FOR_ADMIN, "agent": NOBODY}),
    "read=admin_or_team_director preset": _case(f"GET {TEAMS}/presets/{{preset_id}}/supervisor", "director",
                                                FOR_TEAM_READ, also=("admin",)),
    "read=admin_or_team_director preset+work_item": _case(f"GET {ITEM}/supervisor-view/acceptance", "director",
                                                          FOR_TEAM_READ),
    "read=admin_or_team_director scope": _case(f"GET {TEAMS}/github-scopes/{{scope_id}}/workspaces/readiness",
                                               "director", FOR_TEAM_READ),
    "read=agent_or_user": _case("GET /agent-mail/messages", "agent", {"nobody": NOBODY}),
    "read=agent_or_user own": _case("GET /agent-mail/agent/inbox", "agent", {"nobody": NOBODY}),
    "read=agent_or_user pane": _case("GET /agent-bridge/token", "agent", FOR_SHIM,
                                     query={"target": "deck:0.0", "purpose": "attachment"}),
    "read=agent_or_user preset": _case(f"GET {TEAMS}/presets/{{preset_id}}/summary", "agent", FOR_SHIM),
    "read=agent_or_user scope": _case(f"GET {TEAMS}/github-scopes/{{scope_id}}/coordination-request", "agent",
        FOR_SHIM, answer=(409, "leader_unavailable")),
    "read=agent_or_user work_item": _case(f"GET {TEAMS}/github-work-items/{{item_id}}/scope-revisions", "agent",
                                          FOR_SHIM),
}


def _group(line: str) -> str:
    words = _CASE.sub("", line).split()
    kinds = [sorted({target.split(":")[0] for target in word.split("=", 1)[1].split(",")})
             for word in words if word.startswith(("targets=", "agent_teams="))]
    confirm = ["confirm"] if any(word.startswith("confirm=") for word in words) else []
    flags = [word for word in words if word.startswith("allow_")]
    return " ".join([words[0], *("+".join(kind) for kind in kinds), *confirm, *flags])


def _key(route: str) -> str:
    """The map line of a case's route: a path of the case is under the API mount, except ``/health``."""
    method, path = route.split(" ", 1)
    return route if path == "/health" else f"{method} {API}{path}"


def test_every_rule_has_its_callers():
    mapped = _mapped()
    assert set(CASES) == {_group(line) for line in mapped.values() if " inline" not in line}
    for group, case in CASES.items():
        assert _group(mapped[_key(case.route)]) == group, case.route
        assert case.passes and (case.refused or group in {"open", "read=public"}), group


def _code(response):
    if response.status_code < 400:
        return None
    detail = response.json().get("detail")
    return detail.get("code", detail.get("block_code")) if isinstance(detail, dict) else detail


async def _everything(maker) -> dict:
    async with maker() as db:
        return {table.name: sorted(repr(tuple(row)) for row in await db.execute(table.select()))
                for table in Base.metadata.sorted_tables}


@pytest.mark.asyncio
@pytest.mark.parametrize("group", list(CASES))
async def test_the_least_caller_passes_and_the_nearest_are_refused(group, seeded, tmp_path, monkeypatch):
    case, wrong = CASES[group], []
    method, path = case.route.split(" ", 1)
    url = _key(case.route).split(" ", 1)[1].split("{")[0] and _key(case.route).split(" ", 1)[1]
    url = url.replace("{target:path}", "{target}").format(**{**IDS, **case.ids})
    for stub in case.stubs:
        monkeypatch.setattr(*stub)

    async def call(name, gated, maker, expected):
        passing = next(iter(case.passes))
        who = passing if name in ("unconfirmed", "unticketed") else name
        body = case.body
        if name == "unconfirmed":
            body = {key: value for key, value in body.items() if key != "confirm"}
        headers = {}
        if case.ticket and name in case.passes:
            async with maker() as db, CALLERS[case.ticket](gated, db, monkeypatch) as holder:
                token = await holder.get(f"{API}/agent-bridge/token?target=deck:0.0&purpose=attachment")
                headers["X-Synth-City-Terminal-Token"] = token.json()["token"]
        async with maker() as db, CALLERS[who](gated, db, monkeypatch) as caller:
            before = await _everything(maker)
            response = await caller.request(method, url, json=body, params=case.query, headers=headers)
        if (response.status_code, _code(response)) != expected:
            # Never the response text: a caller that wrongly gets through can be handed a new credential.
            wrong.append(f"{name}: expected {expected}, got {response.status_code}")
        return before

    database = shutil.copy(seeded, tmp_path / "refused.db")
    async with _world(database, monkeypatch) as (gated, maker):
        for name, expected in case.refused.items():
            before = await call(name, gated, maker, expected)
            after = await _everything(maker)
            changed = {table for table in after if after[table] != before[table]}
            if changed != case.writes:
                wrong.append(f"{name}: the refusal changed {sorted(changed)}")
    for name, expected in case.passes.items():
        database = shutil.copy(seeded, tmp_path / f"passes-{name}.db")
        async with _world(database, monkeypatch) as (gated, maker):
            await call(name, gated, maker, expected)
    assert not wrong, "\n".join([case.route, *wrong])
