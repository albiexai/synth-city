"""#1181: no escalated or failed item projects "unknown". Every escalated or failed item maps to abandoned_by_operator or attempt_escalated; a reason the dispatcher
does not know is still never echoed.

#2709: what an item or an issue without one waits for, in the words of the reader who asks.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.api.v1 import read_authority
from app.config import settings
from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, DependencyDisplayDecision, GithubRepositoryName, GithubWorkItem,
    TeamGithubScope,
)
from app.services import factory_projection_service as projection
from app.services import shared_read_cache
from app.services.dependency_projection import HIDDEN_TEXT
from app.services.dependency_rules import BaseTarget, HoldReason, to_json
from app.services.github_dispatch_service import ESCALATION_REASONS
from app.services.issue_links_service import Blocker
from app.services.supervisor_caller import SESSION_HEADER, SupervisorCaller
from tests.agent_teams.test_dependency_rules import OPEN, issue, judge
from tests.auth_clients import agent, anonymous, emergency_key, gated_app, member
from tests.factory.test_dependency_projection import REASONS
from tests.factory.test_work_campaign_count import END, START, add, campaign_team, change, numbers, page, read, work

PRIVATE = "synthetic-private-reason-1181"


def _code(status, reason):
    item = SimpleNamespace(dispatch_status=status, escalation_reason=reason, ack_received_at=None)
    legacy = SimpleNamespace(pending_approval_status=None)
    result = projection.waiting(item, legacy, None)
    assert result.actor == "operator"
    assert PRIVATE not in result.model_dump_json()
    return result.reason_code


def test_every_dispatcher_reason_projects_attempt_escalated():
    for status in ("escalated", "failed"):
        for reason in sorted(ESCALATION_REASONS - {"abandoned_by_operator"}):
            assert _code(status, reason) == "attempt_escalated"


def test_an_operator_stop_keeps_its_own_code():
    for status in ("escalated", "failed"):
        assert _code(status, "abandoned_by_operator") == "abandoned_by_operator", status


@pytest.mark.invariant
def test_no_reason_or_an_unrecognized_one_is_the_fixed_generic_code():
    for status in ("escalated", "failed"):
        for reason in (None, "", PRIVATE):
            assert _code(status, reason) == "attempt_escalated"


SECRET = Blocker("o/other", 8, 4321, "secret title", *OPEN)
SECRETS = ("o/other", "4321", "secret title")
WORK = "/api/v1/factory/work-items"


def decision(number, *blockers, **options):
    """What the poll or the reading job decided for issue ``number`` of o/r."""
    return replace(judge(*blockers, **options), issue=("o/r", number))


def because(reason, number):
    case = REASONS[reason][0]
    return decision(number, **case) if isinstance(case, dict) else decision(
        number, issue(case[0]), facts={5: case[1]})


def held(evaluation):
    return {"dependency_hold": {**to_json(evaluation), "source": "poll", "status_note": "for everyone"},
            "dependency_checked_at": evaluation.observed_at}


@pytest_asyncio.fixture
async def world(factory_store, monkeypatch):
    """A campaign in o/r, and another team with o/other. ``app`` is the real one with required sign-in."""
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 0)
    ids = await campaign_team(factory_store, "one")
    ids.scope = ids.scopes["one"]
    await change(factory_store, TeamGithubScope, ids.scope, repo_owner="o", repo_name="r", base_ref="release/v4.7")
    async with factory_store.maker() as db:
        team = AgentTeamPreset(name="Other")
        db.add_all([team, *(GithubRepositoryName(name=name, repository_id=number, checked_at=START)
                            for name, number in (("o/r", 7), ("o/other", 8)))])
        await db.flush()
        other = TeamGithubScope(preset_id=team.id, repo_owner="o", repo_name="other", repo_path="/fake",
                                base_ref="main")
        slot = AgentTeamSlot(preset_id=ids.team, position=0, display_name="Builder", provider="codex-cli",
                             repo_id="fixture", repo_name="r", repo_path="/fake")
        db.add_all([other, slot])
        await db.commit()
        ids.other_team, ids.other, ids.slot = team.id, other.id, slot.id

    async def shown(*decisions, scope=ids.scope):
        async with factory_store.maker() as db:
            base_ref = (await db.get(TeamGithubScope, scope)).base_ref
            db.add_all(DependencyDisplayDecision(
                scope_id=scope, issue_number=each.issue[1], observed_at=each.observed_at,
                evaluation={**to_json(each), "base_ref": base_ref}) for each in decisions)
            await db.commit()

    ids.shown, ids.store = shown, factory_store
    with gated_app(factory_store.maker) as app:
        ids.app = app
        yield ids


@pytest_asyncio.fixture
async def person(world):
    async with world.store.maker() as db, member(world.app, db) as caller:
        yield caller


async def item_of(client, ids, number):
    """The same row from the list and from the details page."""
    row, = [row for row in (await page(client, ids))["items"] if row["item"]["issue_number"] == number]
    detail = (await client.get(f"{WORK}/{row['item']['id']}")).json()["work_item"]
    assert (detail.get("dependencies"), detail["waiting"]) == (row.get("dependencies"), row["waiting"])
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", get_args(HoldReason))
async def test_each_reason_with_and_without_a_work_item(world, person, reason):
    await add(world.store, work(world.scope, 1, pending_reason="no_free_workspace", **held(because(reason, 1))))
    await world.shown(because(reason, 2))
    await read(world.store, r=[1, 2])

    row = await item_of(person, world, 1)
    alone, = (await page(person, world))["campaign"]["not_started"]
    text = REASONS[reason][1].format("#5")
    for info in (row["dependencies"], alone["dependencies"]):
        assert (info["state"], info["reason"], info["text"]) == ("held", reason, text) and "cycle" not in info
    assert (row["category"], row["item"]["dispatch_status"]) == ("queued", "pending")
    assert row["waiting"] == {"actor": "unknown", "reason_code": "dependency_hold", "summary": text, "name": None}


@pytest.mark.asyncio
async def test_unlabelled_issue_shows_label_and_blocker(world, person):
    """The reading job of this test cannot read links, and says so for #3. An issue without a decision says nothing."""
    await world.shown(decision(2, issue(OPEN)))
    await read(world.store, r=[2, 3, 4])
    async with world.store.maker() as db:
        await db.execute(delete(DependencyDisplayDecision).where(DependencyDisplayDecision.issue_number == 4))
        await db.commit()
    rows = (await page(person, world))["campaign"]["not_started"]
    assert {row["reason"] for row in rows} == {"dispatch_label_missing"}
    assert [row.get("dependencies", {}).get("text") for row in rows] == ["Waiting for #5", "Links not read", None]


@pytest.mark.asyncio
async def test_warning_for_started_item(world, person):
    """The item decides whether it has started, not the older decision. ``quiet``: nothing holds or warns these."""
    waits, moment = [issue(OPEN)], START + timedelta(hours=2)
    await add(world.store, work(world.scope, 1, "dispatched", first_brief_at=moment),
              work(world.scope, 2, first_brief_at=moment, **held(decision(2, *waits))),  # a retry
              work(world.scope, 3), work(world.scope, 4, "dispatched"),
              work(world.scope, 5, "merged", first_brief_at=moment, auto_merged_at=moment, **held(decision(5, *waits))))
    await world.shown(*(decision(number, *waits) for number in (1, 3, 4, 5)))
    for number, code in ((1, "owner_ack_required"), (2, "work_queued")):
        row = await item_of(person, world, number)
        info = row["dependencies"]
        assert (info["state"], info["text"]) == ("warning", "Started before #5 was linked")
        assert row["waiting"]["reason_code"] == code
    for quiet in (3, 4, 5):
        assert "dependencies" not in await item_of(person, world, quiet)


async def with_secrets(world):
    """#1 waits for the issue of o/other, and #2, which has no work item, is in a cycle with it."""
    await add(world.store, work(world.scope, 1, **held(decision(1, SECRET))))
    await world.shown(decision(2, SECRET))
    await world.shown(replace(judge(issue(OPEN, 2), target=BaseTarget("o/other", 8, "main", None)),
                              issue=("o/other", 4321)), scope=world.other)
    await read(world.store, r=[1, 2])
    async with world.store.maker() as db:
        item = await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.scope_id == world.scope))
    return WORK + f"?campaign_id={world.campaign}", f"{WORK}/{item}"


def acting_for(monkeypatch, *teams):
    """The read gate finds a live Supervisor pane that acts for these teams."""
    caller = SupervisorCaller(101, 41, 31, frozenset(teams))
    monkeypatch.setattr(read_authority, "resolve_supervisor_caller", AsyncMock(return_value=caller))
    return {SESSION_HEADER: "101"}


@pytest.mark.asyncio
@pytest.mark.parametrize("full_first", [True, False], ids=["full-first", "limited-first"])
@pytest.mark.parametrize("kind", ["Supervisor", "agent", "nobody", "wrong key"])
async def test_two_readers_in_both_orders(world, monkeypatch, kind, full_first):
    """Also the details hide what the list hides. An agent and an unknown caller can read them with sign-in off."""
    paths = await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    monkeypatch.setattr(settings, "signin_required", kind == "Supervisor")
    pane = acting_for(monkeypatch, world.team) if kind == "Supervisor" else {}
    headers = {"X-Synth-City-Operator-Token": "synthetic-wrong-key"} if kind == "wrong key" else pane
    async with world.store.maker() as db, world.store.maker() as other, emergency_key(world.app) as full, (
            agent(world.app, other, slot_id=world.slot) if kind == "agent" else anonymous(world.app)) as limited:
        for path in paths:
            for caller in ((full, limited) if full_first else (limited, full)) * 2:
                answer = await caller.get(path, headers=headers if caller is limited else {})
                assert answer.status_code == 200, answer.text
                shown = [secret in answer.text for secret in SECRETS]
                assert shown == [caller is full] * 3, (path, shown)
                assert (HIDDEN_TEXT in answer.text) is (caller is limited)
                if path == paths[0]:
                    cycle = answer.json()["campaign"]["not_started"][0]["dependencies"]
                    assert (cycle["reason"], cycle["cycle"]["hidden"]) == ("cycle", caller is limited)
                    assert cycle["text"] == ("o/other#4321 and #2 wait for each other" if caller is full else
                                             "#2 and an issue in another repository wait for each other")


@pytest.mark.asyncio
@pytest.mark.parametrize("change_of", ["scope", "name", "team"])
async def test_scope_change_ends_the_cached_answer(world, monkeypatch, change_of):
    """The answer from before stays in the cache, but this reader has no way to it: not with the old tag either."""
    paths = await with_secrets(world)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    pane = acting_for(monkeypatch, world.team, world.other_team)
    async with world.store.maker() as db, member(world.app, db) as user, anonymous(world.app) as supervisor:
        callers = [(supervisor, pane)] + [(user, {})] * (change_of != "team")
        before = {}
        for path in paths:
            for caller, headers in callers:
                answer = await caller.get(path, headers=headers)
                assert all(secret in answer.text for secret in SECRETS), answer.text
                before[path, caller] = answer.headers["etag"]
                again = await caller.get(path, headers=headers | {"If-None-Match": answer.headers["etag"]})
                assert again.status_code == 304
        if change_of == "scope":
            await db.execute(delete(TeamGithubScope).where(TeamGithubScope.id == world.other))
        elif change_of == "name":
            await db.execute(update(GithubRepositoryName).where(
                GithubRepositoryName.name == "o/other").values(conflict=True))
        else:
            acting_for(monkeypatch, world.team)
        await db.commit()
        for (path, caller), tag in before.items():
            answer = await caller.get(path, headers=dict(callers)[caller] | {"If-None-Match": tag})
            assert answer.status_code == 200 and not [secret for secret in SECRETS if secret in answer.text]
            assert HIDDEN_TEXT in answer.text


@pytest.mark.asyncio
async def test_conflict_of_the_own_name_ends_the_cached_answer(world, monkeypatch):
    """An unknown caller sees only the item's own repository. With two numbers nobody knows which one that is."""
    monkeypatch.setattr(settings, "signin_required", False)
    monkeypatch.setattr(shared_read_cache, "READ_TTL_SECONDS", 600)
    await add(world.store, work(world.scope, 1, **held(decision(1, issue(OPEN)))))
    path = f"{WORK}?scope_id={world.scope}"
    async with anonymous(world.app) as caller:
        assert "Waiting for #5" in (await caller.get(path)).text
        async with world.store.maker() as db:
            await db.execute(update(GithubRepositoryName).where(
                GithubRepositoryName.name == "o/r").values(conflict=True))
            await db.commit()
        answer = (await caller.get(path)).text
    assert HIDDEN_TEXT in answer and "issue 5" not in answer


@pytest.mark.asyncio
async def test_finished_campaign_says_nothing_of_today(world, person):
    await with_secrets(world)
    await change(world.store, Campaign, world.campaign, status="finished", finished_at=END)
    body = await page(person, world)
    assert numbers(body["items"]) == [1] and numbers(body["campaign"]["not_started"]) == [2]
    assert body["items"][0]["waiting"]["reason_code"] == "work_queued"
    assert not [word for word in ("dependencies", *SECRETS) if word in json.dumps(body)]


@pytest.mark.asyncio
async def test_old_fields_are_unchanged(factory_client, factory_store, monkeypatch):
    """fixtures/v461_work_answers.json has the answers of v4.6.1 for the same rows. A hold changes ``waiting`` only."""
    monkeypatch.setattr(settings, "signin_required", False)
    recorded = json.loads((Path(__file__).parents[1] / "fixtures" / "v461_work_answers.json").read_text())
    before = {**recorded["list"], "items": recorded["items"]}
    assert (await factory_client.get(WORK, params={"limit": 13})).json() == before
    escalated = factory_store.ids.by_status["escalated"]
    assert (await factory_client.get(f"{WORK}/{escalated}")).json() == recorded["detail"]

    row = next(row for row in before["items"] if row["item"]["dispatch_status"] == "pending")
    hold = held(replace(judge(issue(OPEN)), issue=("fixture/shared", row["item"]["issue_number"])))
    async with factory_store.maker() as db:
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.id == row["item"]["id"]).values(
            **hold, updated_at=datetime(2026, 9, 30, 12)))
        await db.commit()
    after = (await factory_client.get(f"{WORK}/{row['item']['id']}")).json()["work_item"]
    assert after.pop("dependencies")["state"] == "held"
    assert after.pop("waiting")["reason_code"] == "dependency_hold" and row.pop("waiting")
    assert after == row
