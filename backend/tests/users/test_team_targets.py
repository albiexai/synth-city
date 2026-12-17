"""Verify that authority targets resolve only to their current team."""

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database import Base
from app.models.database import (
    AgentPaneBinding,
    AgentTeamPreset,
    AgentTeamSlot,
    Campaign,
    CampaignDesignFinding,
    CampaignDesignReview,
    FactoryContextKey,
    GithubWorkItem,
    GithubWorkspace,
    MailTeamMember,
    TeamGithubScope,
)
from app.services.team_targets import team_for, team_for_route
from app.utils import peer_process

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def targets(db):
    now = datetime.now()
    db.add_all([AgentTeamPreset(id=1, name="A"), AgentTeamPreset(id=2, name="B")])
    await db.flush()
    db.add_all([
        TeamGithubScope(id=11, preset_id=1, repo_owner="test", repo_name="a", repo_path="/test/a"),
        TeamGithubScope(id=12, preset_id=2, repo_owner="test", repo_name="b", repo_path="/test/b"),
        AgentTeamSlot(id=41, preset_id=1, display_name="A", provider="codex",
                      repo_id="test-a", repo_path="/test/a", repo_name="a"),
        FactoryContextKey(key_kind="team", numeric_id=1, context_key="team-a"),
        FactoryContextKey(key_kind="team", numeric_id=1, context_key="old-team-a", retired_at=now),
        FactoryContextKey(key_kind="scope", numeric_id=2, context_key="scope-b"),
        FactoryContextKey(key_kind="team", numeric_id=3, context_key="deleted-team"),
        Campaign(id=51, preset_id=1, team_context_key="team-a", selector="milestone:a", started_at=now),
        Campaign(id=52, preset_id=1, team_context_key="old-team-a", selector="milestone:old", started_at=now),
        Campaign(id=53, preset_id=2, team_context_key="scope-b", selector="milestone:b", started_at=now),
        Campaign(id=54, preset_id=3, team_context_key="deleted-team", selector="milestone:gone", started_at=now),
    ])
    await db.flush()
    db.add_all([
        GithubWorkItem(id=21, scope_id=11, issue_number=1, issue_title="Test",
                       issue_url="https://example.test/a/issues/1", github_updated_at=now),
        GithubWorkspace(id=31, scope_id=11, path="/test/a"),
        GithubWorkspace(id=32, scope_id=12, path="/test/b"),
        *(MailTeamMember(id=member_id, identity_key=f"member-{member_id}", display_name="Member", repo_path="/test",
                         repo_id=f"member-{member_id}", repo_name="member", team_preset_id=team)
          for member_id, team in ((81, 1), (82, None), (83, 2))),
        CampaignDesignReview(id=61, campaign_id=51, scope_id=11, scope_context_key="scope-a",
                             repo_owner="test", repo_name="a", source_issue_number=1,
                             feature_digest="test", reference={}, deliveries=[], integration_ref="test", preview={}),
    ])
    await db.flush()
    db.add(CampaignDesignFinding(id=71, review_id=61, position=1, element="Test", kind="differs",
                                 severity="low", detail="Fixture", marker="test", publication="pending"))
    await db.flush()


@pytest.mark.parametrize(("kind", "raw"), [
    ("preset", "1"), ("scope", "11"), ("work_item", "21"), ("workspace", "31"),
    ("slot", "41"), ("campaign", "51"), ("design_finding", "71"), ("member", "81"),
])
async def test_resolves_live_team_for_each_kind(db, targets, kind, raw):
    assert await team_for(db, kind, raw) == 1
    assert await team_for(db, kind, "900") is None


@pytest.mark.parametrize("raw", ["", "abc", "0", "-1", "1.5", str(2**63), "9" * 30])
async def test_rejects_malformed_or_out_of_range_ids(db, targets, raw):
    assert await team_for(db, "preset", raw) is None


@pytest.mark.parametrize("raw", ["1", "01", "+1", " 1 ", "1.0"])
async def test_resolves_equivalent_route_integers(db, targets, raw):
    assert await team_for(db, "preset", raw) == 1


async def test_largest_supported_id(db):
    last_id = 2**63 - 1
    db.add(AgentTeamPreset(id=last_id, name="Largest supported ID"))
    await db.flush()
    assert await team_for(db, "preset", str(last_id)) == last_id


@pytest.mark.parametrize(("stat", "expected"), [((1, "10"), 1), ((1, "11"), None), (None, None)])
async def test_pane_resolution_requires_the_live_process_binding(db, targets, monkeypatch, stat, expected):
    db.add(AgentPaneBinding(preset_id=1, pane_pid=100, pane_proc_start="10", tmux_target="other:0.0"))
    await db.flush()
    monkeypatch.setattr(peer_process, "_run_tmux", lambda *_: "$1\tdeck\t0.0\t%1\t100\t0\n")
    monkeypatch.setattr(peer_process, "read_proc_stat", lambda _: stat)
    assert await team_for(db, "pane", "%1") == expected
    assert await team_for(db, "pane", "deck:0.0") == expected
    assert await team_for(db, "pane", "other:0.0") is None
    assert await team_for_route(
        db, (("preset", "preset_id"), ("pane", "target")), {"preset_id": "1", "target": "1"},
    ) is None


async def test_member_resolves_to_its_own_team_and_a_teamless_member_to_none(db, targets):
    assert [await team_for(db, "member", raw) for raw in ("81", "82", "83")] == [1, None, 2]


@pytest.mark.parametrize("campaign_id", ["52", "53", "54"])
async def test_campaign_requires_a_live_team_lifetime(db, targets, campaign_id):
    assert await team_for(db, "campaign", campaign_id) is None


@pytest.mark.parametrize(("params", "expected"), [
    ({"scope_id": "11", "workspace_id": "31"}, 1),
    ({"scope_id": "11", "workspace_id": "32"}, None),
    ({"scope_id": "11", "workspace_id": "999"}, None),
    ({"scope_id": "11", "workspace_id": "bad"}, None),
    ({"scope_id": "11"}, None),
])
async def test_route_requires_all_targets_to_resolve_to_one_team(db, targets, params, expected):
    route_targets = (("scope", "scope_id"), ("workspace", "workspace_id"))
    assert await team_for_route(db, route_targets, params) == expected


async def test_route_without_targets_has_no_team(db):
    assert await team_for_route(db, (), {}) is None
