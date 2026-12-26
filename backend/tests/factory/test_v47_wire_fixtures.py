"""#2793 (DP-K1a): the v4.7 responses that released clients must still read, kept as files.

Each file in tests/fixtures/v47_wire holds what the real app answers a signed-in member, one response on a line. The
client tests of DP-K1 (#2718) decode these files. A change of an answer fails here first. To write them again:

    WRITE_V47_WIRE=1 python -B -m pytest tests/factory/test_v47_wire_fixtures.py
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import delete

from app.models.database import AgentTeamPreset, Campaign, TeamGithubScope
from app.services import factory_audit_service as audit
from app.services import factory_projection_service as projection
from app.services.agent_team_campaign_service import AgentTeamCampaignService, agent_team_campaign_service
from app.services.agent_team_summary_service import agent_team_summary_service
from app.services.github_client import github_client
from tests.agent_teams.test_dependency_rules import NOT_PLANNED, OPEN, issue
from tests.factory.test_factory_projection_reasons import decision, held, person, world  # noqa: F401 - fixtures
from tests.factory.test_work_campaign_count import START, add, change, read, work

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v47_wire"
NOW = (START + timedelta(days=3, hours=2, minutes=5)).replace(tzinfo=timezone.utc)
READ_AT = NOW.replace(tzinfo=None) - timedelta(minutes=1)  # the last reading of GitHub: not yet stale
BASE = "release/v4.7"  # the base branch of the fixture repository
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)?")
STARTED = datetime.now(timezone.utc) - timedelta(minutes=1)  # later times were made by this run


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(projection, "utc_now", lambda: NOW)
    monkeypatch.setattr(agent_team_summary_service, "campaign", AgentTeamCampaignService(wall_clock=lambda: NOW))
    monkeypatch.setattr(agent_team_campaign_service, "wall_clock", lambda: NOW)  # the Work page's "stale"
    monkeypatch.setattr(github_client, "_client", Mock(side_effect=AssertionError("a read asked GitHub")))
    agent_team_summary_service._cache.clear()


def stable(value):
    """A time made by this run, and the creation time in a context key, get a fixed value of the same form."""
    if isinstance(value, dict):
        return {key: stable(each) for key, each in value.items()}
    if isinstance(value, list):
        return [stable(each) for each in value]
    if not isinstance(value, str):
        return value
    if match := STAMP.fullmatch(value):
        at = datetime.fromisoformat(value)
        if STARTED < at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc) + timedelta(hours=1):
            return NOW.strftime("%Y-%m-%dT%H:%M:%S") + (".000000" if match[1] else "") + (match[2] or "")
    return re.sub(r"(?<=:)20\d{18}\b", "20260901120000000000", value)


def merged(world, number, at):  # noqa: F811
    return work(world.scope, number, "merged", auto_merged_at=at, pr_number=100 + number, dispatch_base_ref=BASE)


def blocked(world, state):  # noqa: F811
    """#1 has a work item that waits for #5, an issue in ``state``."""
    return work(world.scope, 1, **held(decision(1, issue(state, 5))))


async def unread_repository(world):  # noqa: F811
    await add(world.store, TeamGithubScope(preset_id=world.team, repo_owner="o", repo_name="second",
                                           repo_path="/fake", base_ref=BASE, enabled=True, created_at=START))
    await read(world.store, at=READ_AT, r=[1, 2])


async def before_first_reading(world):  # noqa: F811
    await add(world.store, work(world.scope, 1, "dispatched"))


async def finished_with_uncertain(world):  # noqa: F811
    await add(world.store, merged(world, 1, START + timedelta(days=1)), merged(world, 2, START + timedelta(days=2)))
    async with world.store.maker() as db:  # a delivery that names no issue
        await audit.record_event(
            db, event_kind="delivery_evidence", source="test", occurred_at=START, team_preset_id=world.team,
            actor=audit.derive_actor(actor_kind="operator"), delivery_outcome="delivered", action_outcome="applied")
        await db.commit()
    await read(world.store, at=READ_AT, r=[-1, -2, -9])


async def held_item(world):  # noqa: F811
    await add(world.store, blocked(world, OPEN))
    await read(world.store, at=READ_AT, r=[1, 5])


async def not_started_with_reason(world):  # noqa: F811
    await world.shown(decision(2, issue(OPEN, 5)))
    await read(world.store, at=READ_AT, r=[2, 5])


async def dependency_problems(world):  # noqa: F811
    await add(world.store, blocked(world, NOT_PLANNED))
    await read(world.store, at=READ_AT, r=[1, 5])


async def deliveries(world):  # noqa: F811
    now = NOW.replace(tzinfo=None)
    await add(world.store, merged(world, 1, now - timedelta(minutes=30)), merged(world, 2, now - timedelta(hours=3)),
              merged(world, 3, START - timedelta(days=1)))
    await read(world.store, at=READ_AT, r=[-1, -2, -3, 4])


async def deliveries_without_start(world):  # noqa: F811
    """A team that names a milestone and has no campaign record, so no start is known."""
    async with world.store.maker() as db:
        await db.execute(delete(Campaign))
        await db.commit()
    await change(world.store, AgentTeamPreset, world.team, backlog_milestone="current")
    await deliveries(world)


def backlog_unknown(note):
    def check(summary, listed):
        for part, key in ((summary["campaign"], "backlog_note"), (listed["campaign"], "note")):
            assert part[key] == note
        assert (summary["campaign"]["not_started_count"], summary["campaign"]["in_scope_count"]) == (None, None)
        assert listed["campaign"]["in_scope"] is None
        if note == "partial":
            assert {each["state"] for each in summary["campaign"]["backlog_repositories"]} == {"read", "unread"}
    return check


def check_finished(summary, listed):
    for part in (summary["campaign"], listed["campaign"]):
        counts = part["counts"]
        assert (counts["done"], counts["total"], part["uncertain_closed_count"]) == (2, 2, 1)
    assert summary["campaign"]["not_started_count"] == 0


def check_held(summary, listed):
    row, = listed["items"]
    assert (row["dependencies"]["state"], row["waiting"]["reason_code"]) == ("held", "dependency_hold")


def check_not_started(summary, listed):
    entry, = [each for each in listed["campaign"]["not_started"] if each["issue_number"] == 2]
    assert (entry["reason"], entry["dependencies"]["state"]) == ("dispatch_label_missing", "held")


def check_problems(summary):
    assert summary["dependency_problem_count"] == len(summary["dependency_problems"]) == 1
    assert summary["dependency_problems"][0]["reason"] == "blocker_cancelled"


def check_deliveries(summary):
    campaign = summary["campaign"]
    assert [each["issue_number"] for each in campaign["delivered_recent"]] == [1, 2, 3]
    assert sum(campaign["delivered_per_hour"]["counts"]) == 2
    assert campaign["delivered_since_start"]["count"] == 2


def check_without_start(summary):
    campaign = summary["campaign"]
    assert {"delivered_recent", "delivered_per_hour"} <= campaign.keys()
    assert "delivered_since_start" not in campaign


# One file for each case: how to build it, whether a client also reads the Work page for it, and what it must show.
CASES = {
    "unread_repository": (unread_repository, True, backlog_unknown("partial")),
    "before_first_reading": (before_first_reading, True, backlog_unknown("reading")),
    "finished_with_uncertain": (finished_with_uncertain, True, check_finished),
    "held_item": (held_item, True, check_held),
    "not_started_with_reason": (not_started_with_reason, True, check_not_started),
    "dependency_problems": (dependency_problems, False, check_problems),
    "deliveries": (deliveries, False, check_deliveries),
    "deliveries_without_start": (deliveries_without_start, False, check_without_start),
}


@pytest.mark.parametrize("name", CASES)
async def test_the_fixture_is_what_the_app_answers(world, person, name):  # noqa: F811
    build, with_work_page, check = CASES[name]
    await build(world)
    paths = {"summary": f"/api/v1/agent-teams/presets/{world.team}/summary"}
    if with_work_page:
        paths["work"] = f"/api/v1/factory/work-items?campaign_id={world.campaign}"
    answers = {}
    for view, path in paths.items():
        response = await person.get(path)
        assert response.status_code == 200, response.text
        answers[view] = stable(response.json())
    check(*answers.values())

    file = FIXTURES / f"{name}.json"
    if os.environ.get("WRITE_V47_WIRE"):
        lines = ",\n".join(f"{json.dumps(view)}: {json.dumps(answer)}" for view, answer in answers.items())
        file.write_text(f"{{\n{lines}\n}}\n", encoding="utf-8")
    recorded = json.loads(file.read_text(encoding="utf-8"))
    assert answers == recorded
    # Equal values of another type, such as 1 for true, are a change of the wire.
    assert json.dumps(answers, sort_keys=True) == json.dumps(recorded, sort_keys=True)
