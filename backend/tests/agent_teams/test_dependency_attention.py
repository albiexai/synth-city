"""#2707: the team summary names what someone must do about a dependency, in the words of the reader who asks."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.api.v1 import external_agent_mail
from app.models.database import (
    DependencyDisplayDecision, FactoryUser, GithubApprovalRequest, GithubWorkItem, MailExternalActor, TeamGithubScope,
)
from app.services import dependency_problems_service
from app.services.agent_team_summary_service import agent_team_summary_service
from app.services.dependency_projection import HIDDEN_TEXT
from app.services.dependency_rules import BaseTarget
from app.services.supervisor_caller import SESSION_HEADER, SupervisorCaller
from tests.agent_teams.test_agent_team_campaign import store_readings
from tests.agent_teams.test_dependency_rules import COMPLETED, NOT_PLANNED, OPEN, issue, judge
from tests.auth_clients import agent, anonymous, emergency_key
from tests.factory.conftest import factory_store  # noqa: F401 - the fixture
from tests.factory.test_factory_projection_reasons import (  # noqa: F401 - with the fixtures
    CANCELLED_SECRET, decision, held, person, problems, secrets_named, with_secrets, world,
)
from tests.factory.test_work_campaign_count import START, add, change, numbers, work

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

READY, DESIGN = "albiex-synth-city-ready", "albiex-synth-city-design"
MARK = {"kind": "waiting", "audit_event_id": 7, "dependency_issue_number": 5}


async def read(world, labels):  # noqa: F811
    """One round of the reading job. ``labels``: of each open issue of the campaign, by number."""
    async def issues(owner, repo, number):
        return [{"number": key, "title": f"Issue {key}", "state": "open", "state_reason": None,
                 "labels": [{"name": name} for name in names]} for key, names in labels.items()]

    client = SimpleNamespace(list_milestones=AsyncMock(return_value=[{"number": 7, "title": "current"}]),
                             list_milestone_issues=issues)
    async with world.store.maker() as db:
        await store_readings(db, client, at=(START + timedelta(days=3)).replace(tzinfo=timezone.utc),
                             every_scope=False)


async def summary(caller, world, headers=None, *, cached=False, **params):  # noqa: F811
    if not cached:
        agent_team_summary_service._cache.clear()
    answer = await caller.get(f"/api/v1/agent-teams/presets/{world.team}/summary", params=params, headers=headers or {})
    assert answer.status_code == 200, answer.text
    return answer


async def named(caller, world, **params):  # noqa: F811
    """The problems of the summary. The filtered Work page has exactly the same items and issues."""
    body = (await summary(caller, world, **params)).json()
    found = body["dependency_problems"]
    assert body["dependency_problem_count"] == len(found)
    items = (await problems(caller, team_id=world.team, **params)).json()["items"]
    campaign = (await problems(caller, campaign_id=world.campaign, **params)).json()["campaign"]
    listed = {*numbers(items), *numbers(campaign.get("not_started") or [])}
    assert {number for each in found for number in each["issue_numbers"]} == listed
    return found


def stopped(world, number=1, *links, mark=None, event=7, **values):  # noqa: F811
    """A started and stopped item with a "waiting" mark, and what the poll found out about the issue of the mark."""
    found = decision(number, *links, mark=mark or issue(COMPLETED), mark_event_id=event, started=True)
    return work(world.scope, number, **{
        "status": "escalated", "attention_disposition": MARK, "first_brief_at": START, **held(found), **values})


async def test_cycle_is_named_once(world, person):  # noqa: F811
    await add(world.store, *(work(world.scope, number, **held(decision(number, issue(OPEN, blocker))))
                             for number, blocker in ((1, 2), (2, 1), (3, 1))))

    assert await named(person, world) == [{
        "scope_id": world.scope, "repository": "o/r", "reason": "cycle", "issue_numbers": [1, 2],
        "text": "#1 and #2 wait for each other", "action": "change_link"}]


async def test_problem_of_an_issue_without_a_work_item(world, person):  # noqa: F811
    """One entry for each pair. What only waits and what has started says nothing."""
    cancelled = issue(NOT_PLANNED), issue(NOT_PLANNED, 6)
    await add(world.store, work(world.scope, 1, **held(decision(1, *cancelled, issue(OPEN, 8)))),
              work(world.scope, 3, "dispatched", first_brief_at=START))
    await world.shown(decision(2, issue(NOT_PLANNED)), decision(3, *cancelled), decision(4, issue(OPEN, 8)))
    await read(world, {2: [READY], 4: [READY]})

    found = await named(person, world)

    assert [(each["issue_numbers"], each["blocker"]["number"], each.get("work_item_id") is not None)
            for each in found] == [([1], 5, True), ([1], 6, True), ([2], 5, False)]
    assert {each["reason"] for each in found} == {"blocker_cancelled"}
    assert found[2]["text"] == found[2]["blocker"]["text"] == "#5 was cancelled. Remove or replace the link"


@pytest.mark.parametrize("waiting, text", [
    ("item", "#5 has no ready label and #1 waits for it"), ("issue", "#5 has no ready label and #2 waits for it"),
    ("both", "#5 has no ready label and #1 and #2 wait for it"),
    ("not-read", "#5 has no ready label and #1 waits for it"), ("mark", "#5 has no ready label and #1 waits for it"),
    ("link", "#5 has no ready label and #1 waits for it")])
async def test_unlabelled_blocker_without_work_is_named_once(world, person, waiting, text):  # noqa: F811
    """``not-read``: a poll withdraws a queued item without the label. ``link``: it stays when the mark is replaced."""
    if waiting in ("mark", "link"):
        await add(world.store, stopped(world, mark=issue(OPEN)) if waiting == "mark" else stopped(
            world, 1, issue(OPEN), mark=issue(OPEN, 8), event=6, first_brief_at=None))
    elif waiting != "issue":
        await add(world.store, work(world.scope, 1, **held(decision(1, issue(OPEN)))))
    await world.shown(decision(2, issue(OPEN)), decision(5))
    await read(world, {5: [], 2: [READY] if waiting in ("issue", "both") else [],
                       **({} if waiting == "not-read" else {1: [READY]})})

    assert await named(person, world) == [{
        "scope_id": world.scope, "repository": "o/r", "reason": "label_missing", "issue_numbers": [5], "text": text,
        "action": "add_label"}]


@pytest.mark.parametrize("case", ["waits", "unknown", "labelled", "design", "has-work", "work-elsewhere",
                                  "unlabelled-issue", "unlabelled-item", "unlabelled-stopped", "stopped-not-read",
                                  "stopped-unbriefed", "started-again", "replaced-mark"])
async def test_unlabelled_blocker_that_waits_itself_is_quiet(world, person, case):  # noqa: F811
    """Also one that nobody has decided about, and one that no labelled work waits for now."""
    waiting = decision(1, issue(OPEN))
    not_read = {"stopped-not-read": {}, "stopped-unbriefed": {"first_brief_at": None},
                "started-again": {"status": "pending"}}
    if case in ("unlabelled-stopped", "replaced-mark", *not_read):
        await add(world.store, stopped(world, 1, issue(OPEN), mark=issue(OPEN), **not_read.get(case, {}))
                  if case != "replaced-mark" else stopped(world, mark=issue(OPEN), event=6))
    elif case != "unlabelled-issue":
        await add(world.store, work(world.scope, 1, **held(waiting)))
    if case == "has-work":
        await add(world.store, work(world.scope, 5))
    if case == "work-elsewhere":  # another team has the same repository
        await change(world.store, TeamGithubScope, world.other, repo_owner="O", repo_name="R")
        await add(world.store, work(world.other, 5))
    await read(world, {5: {"labelled": [READY], "design": [DESIGN]}.get(case, []),
                       **({} if case in not_read else {1: [] if case.startswith("unlabelled") else [READY]})})
    async with world.store.maker() as db:  # the reading job of this test could not read the links
        await db.execute(delete(DependencyDisplayDecision))
        await db.commit()
    await world.shown(waiting, *([] if case == "unknown" else
                                 [decision(5, *([issue(OPEN, 8)] if case == "waits" else []))]))

    assert await named(person, world) == []


@pytest.mark.parametrize("case", ["done", "open", "cancelled", "another-mark", "queued", "no-mark", "never-started",
                                  "another-branch"])
async def test_stopped_waiting_item_returns_when_its_dependency_is_done(world, person, case):  # noqa: F811
    """An item that never started also needs its links: a retry would only be held."""
    changes = {"open": {"mark": issue(OPEN)}, "cancelled": {"mark": issue(NOT_PLANNED)}, "another-mark": {"event": 6},
               "queued": {"status": "pending"}, "no-mark": {"attention_disposition": None},
               "never-started": {"first_brief_at": None}}.get(case, {})
    await add(world.store, stopped(world, 1, issue(OPEN, 8), **changes))
    if case == "another-branch":
        await change(world.store, TeamGithubScope, world.scope, base_ref="main")
    async with world.store.maker() as db:
        item = await db.scalar(select(GithubWorkItem.id).where(GithubWorkItem.scope_id == world.scope))

    assert await named(person, world) == ([{
        "scope_id": world.scope, "repository": "o/r", "reason": "dependency_done", "issue_numbers": [1],
        "work_item_id": item, "text": "#5 is done. This item can be retried", "action": "retry",
    }] if case == "done" else [])


@pytest.mark.parametrize("first, text", [
    ("pull request", "#5 is done. The pull request of this item comes first"),
    ("approval", "#5 is done. The open approval of this item comes first"),
    ("continuation", "#5 is done. The continuation of this item comes first")])
async def test_text_follows_retry_eligibility(world, person, first, text):  # noqa: F811
    item = stopped(world, **{"pull request": {"pr_number": 9},
                             "continuation": {"active_scope_revision": 1}}.get(first, {}))
    await add(world.store, item)
    if first == "approval":
        members = world.store.ids.members
        await add(world.store, GithubApprovalRequest(
            work_item_id=item.id, request_kind="initial_plan", dispatch_nonce="n", approval_round=1,
            owner_member_id=members[1], leader_member_id=members[0], request_fingerprint="f", status="pending"))

    entry, = await named(person, world)
    assert entry["text"] == text and "action" not in entry


async def test_65th_problem_is_counted_and_reachable(world, person):  # noqa: F811
    await add(world.store, stopped(world, 90),
              *(work(world.scope, number, **held(decision(number, issue(NOT_PLANNED, 99)))) for number in range(1, 64)),
              *(work(world.scope, number, **held(decision(number, issue(OPEN, 161 - number)))) for number in (80, 81)))

    body = (await summary(person, world)).json()
    assert body["dependency_problem_count"] == 65
    assert [each["issue_numbers"] for each in body["dependency_problems"]] == [
        [90], [80, 81], *([number] for number in range(1, 63))]
    listed, cursor = [], None
    while cursor or not listed:
        answer = (await problems(person, team_id=world.team, **({"cursor": cursor} if cursor else {}))).json()
        listed, cursor = listed + numbers(answer["items"]), answer["next_cursor"]
    assert sorted(listed) == [*range(1, 64), 80, 81, 90]


async def supervisor_of(world, monkeypatch):  # noqa: F811
    """The headers of a live Supervisor pane that acts for this team."""
    user, actor = FactoryUser(github_login="owner", display_name="Owner", role="member"), MailExternalActor(
        actor_key="fixture", display_name="Supervisor", token_hash="fixture")
    await add(world.store, user)
    actor.owner_user_id = user.id
    await add(world.store, actor)
    caller = SupervisorCaller(101, actor.id, user.id, frozenset({world.team}))

    async def resolved(request, db):
        request.state.supervisor_caller = caller
        return caller

    monkeypatch.setattr(external_agent_mail, "resolve_supervisor_caller", resolved)
    return {SESSION_HEADER: "101"}


@pytest.mark.parametrize("full_first", [True, False], ids=["full-first", "limited-first"])
@pytest.mark.parametrize("kind", ["agent", "Supervisor"])
async def test_limited_reader_after_a_full_reader(world, monkeypatch, kind, full_first):  # noqa: F811
    """#1 and #3 wait for an issue of a repository that the limited reader may not see. It waits for #2 and #6."""
    await with_secrets(world)
    await add(world.store, work(world.scope, 3, **held(decision(3, CANCELLED_SECRET))),
              work(world.other, 4321, **held(replace(judge(
                  issue(OPEN, 2), issue(OPEN, 6), target=BaseTarget("o/other", 8, "main", None)),
                  issue=("o/other", 4321)))))
    await world.shown(decision(6))
    await read(world, {1: [READY], 2: [READY], 3: [READY], 6: []})
    moments, pane = set(), await supervisor_of(world, monkeypatch) if kind == "Supervisor" else {}
    agent_team_summary_service._cache.clear()
    async with world.store.maker() as db, emergency_key(world.app) as full, (
            agent(world.app, db, slot_id=world.slot) if kind == "agent" else anonymous(world.app)) as limited:
        for caller in ((full, limited) if full_first else (limited, full)) * 2:
            answer = await summary(caller, world, pane if caller is limited else {}, cached=True)
            moments.add(answer.json()["checked_at"])
            named = secrets_named(answer.json())  # the summary gives the repository and number, never the title
            assert (all(named[:2]) if caller is full else not any(named)), named
            other = "o/other#4321" if caller is full else "an issue in another repository"
            assert [each["text"] for each in answer.json()["dependency_problems"]] == [
                "o/other#4321 and #2 wait for each other" if caller is full else f"#2 and {other} wait for each other",
                f"{other} was cancelled. Remove or replace the link" if caller is full else HIDDEN_TEXT,
                f"#6 has no ready label and {other} waits for it"]
    assert len(moments) == 1  # every answer came from one cached reading


async def test_filter_lists_what_the_summary_counts(world, person):  # noqa: F811
    """For every case at once, and with the filters of the page. ``named`` compares the two."""
    owned = {"owner_slot_id": world.slot}
    await add(world.store, stopped(world, 1, **owned), stopped(world, 2, pr_number=9),
              work(world.scope, 3, **held(decision(3, issue(NOT_PLANNED))), **owned),
              work(world.scope, 4, **held(decision(4, issue(OPEN, 11)))),
              work(world.scope, 5, **held(decision(5, issue(OPEN, 6)))),
              work(world.scope, 6, **held(decision(6, issue(OPEN, 5)))), work(world.scope, 7),
              work(world.other, 8, **held(decision(8, issue(NOT_PLANNED)))))
    await world.shown(decision(11), decision(12, issue(NOT_PLANNED)), decision(13))
    await read(world, {11: [], 12: [], 13: []})

    def reasons(found):
        return [(each["reason"], each["issue_numbers"]) for each in found]

    everything = [("dependency_done", [1]), ("dependency_done", [2]), ("cycle", [5, 6]),
                  ("blocker_cancelled", [3]), ("label_missing", [11]), ("blocker_cancelled", [12])]
    assert reasons(await named(person, world)) == everything
    assert reasons(await named(person, world, scope_id=world.scope)) == everything
    assert reasons(await named(person, world, provider="codex-cli")) == [everything[0], everything[3]]


async def test_what_was_not_read_is_absent(world, person, monkeypatch):  # noqa: F811
    """A failed read is not "no problems", and it changes nothing else. A read for one item never has the fields."""
    item = stopped(world)
    await add(world.store, item)
    fields = {"dependency_problems", "dependency_problem_count"}
    before = (await summary(person, world)).json()
    assert fields <= before.keys()
    assert not fields & (await summary(person, world, work_item_id=item.id)).json().keys()

    monkeypatch.setattr(dependency_problems_service, "load_dependencies", AsyncMock(side_effect=RuntimeError("x")))
    after = (await summary(person, world)).json()
    assert not fields & after.keys()
    for same in ("coverage_complete", "coverage_reason", "hold_code", "attention"):
        assert after[same] == before[same], same
