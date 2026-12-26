"""What each reader may know about the issues that an item waits for (v4.7 DP-D15a)."""
import json
from dataclasses import replace
from datetime import datetime
from typing import get_args

import pytest
from pydantic import BaseModel
from sqlalchemy import delete, text as sql, update

import app.main  # noqa: F401  # it loads every response model
from app.api.v1.read_authority import ActorReadIdentity
from app.models.database import (
    AgentTeamPreset, FactoryUser, GithubRepositoryName, MailAgentSession, MailExternalActor, TeamDirector,
    TeamGithubScope,
)
from app.services.dependency_display_service import Cycle
from app.services.dependency_projection import Reader, project, project_cycle, reader_for
from app.services.dependency_rules import BaseTarget, HoldReason, from_json, to_json
from app.services.issue_links_service import Blocker
from app.services.principal import Principal
from tests.agent_teams.test_dependency_rules import (
    COMPLETED, ELSEWHERE, MERGED, NOT_PLANNED, OPEN, REOPENED, TARGET, UNREAD_PULL, UNRESOLVED, issue, judge,
)
from tests.test_auth_clients import TEAM_ID
from tests.test_auth_clients import session_maker as session_maker

pytestmark = pytest.mark.invariant

HIDDEN = "Waiting for an issue in another repository"
SECRET = Blocker("secret-owner/secret-name", 99, 4321, "secret title", *OPEN)
SECRETS = ("secret", "4321", "github.com")
FULL = Reader(frozenset({"o/r", "o/other"}))


def raw(value):
    return value.model_dump_json()


REASONS = {
    "links_unread": ({"status": "unread", "complete": False, "read_at": None}, "Links not read"),
    "blocker_unknown": ({"complete": False}, "Blocked by an issue that cannot be read"),
    "repository_unresolved": (
        (COMPLETED, UNRESOLVED), "The repository of {} was renamed or moved, and its records cannot be matched yet"),
    "blocker_cancelled": ((NOT_PLANNED, {}), "{} was cancelled. Remove or replace the link"),
    "blocker_reopened": ((REOPENED, MERGED), "{} was reopened"),
    "merge_unproven": ((OPEN, UNREAD_PULL), "The merge of {} cannot be proven"),
    "merge_not_in_base": ((COMPLETED, ELSEWHERE), "{} is merged, but not in release/v4.7"),
    "blocked": ((OPEN, {}), "Waiting for {}"),
}


@pytest.mark.parametrize("started", [False, True], ids=["held", "warning"])
@pytest.mark.parametrize("reason", get_args(HoldReason))
def test_each_reason_has_its_text(reason, started):
    case, text = REASONS[reason]
    if isinstance(case, dict):
        info = project(judge(started=started, **case), FULL, held=not started)
        blockers = []
    else:
        state, facts = case
        info = project(judge(issue(state), issue(COMPLETED, 6), facts={5: facts}, started=started), FULL,
                       held=not started)
        if started and reason == "blocked":
            text = "Started before {} was linked"
        text = text.format("#5")
        blockers = [{"repository": "o/r", "number": 5, "title": "issue 5", "url": "https://github.com/o/r/issues/5",
                     "reason": reason, "text": text, "hidden": False}]
    assert json.loads(raw(info)) == {
        "state": "warning" if started else "held", "reason": reason, "text": text, "blockers": blockers,
        "read_at": None if reason == "links_unread" else "2026-12-24T04:29:59.123456Z",
    }


def test_merge_without_a_verified_link_says_so():
    unlinked = {**UNREAD_PULL, "link_unverified": True, "unproven": "unreadable"}  # the missing link comes first
    for state, facts, text in (
            (OPEN, unlinked,
             "The merge of #5 cannot be proven: no verified link between the issue and its pull request"),
            (NOT_PLANNED, unlinked, "#5 was cancelled. Remove or replace the link")):
        evaluation = judge(issue(state), facts={5: facts})
        assert from_json(to_json(evaluation)) == evaluation
        info = project(evaluation, FULL, held=True)
        assert info.text == info.blockers[0].text == text
    hidden = project(judge(SECRET, facts={4321: unlinked}), FULL, held=True)
    assert (hidden.reason, hidden.text) == ("merge_unproven", HIDDEN)


@pytest.mark.parametrize("started", [False, True], ids=["held", "warning"])
@pytest.mark.parametrize("records", [UNREAD_PULL, UNRESOLVED], ids=["merge", "repository"])
@pytest.mark.parametrize("unproven, detail", [
    ("unreadable", "the factory could not read it on GitHub"),
    ("too_many_requests", "the check needs more requests than one round allows"),
])
def test_text_says_why_a_merge_is_not_proven(unproven, detail, records, started):
    facts = {**records, "unproven": unproven}
    evaluation = judge(issue(COMPLETED), facts={5: facts}, started=started)
    assert from_json(to_json(evaluation)) == evaluation
    info, plain = (project(each, FULL, held=not started) for each in (
        evaluation, judge(issue(COMPLETED), facts={5: records}, started=started)))
    assert info.text == info.blockers[0].text == f"{plain.text}: {detail}" and info.reason == plain.reason
    # A reader who may not see the issue learns nothing more.
    secret = replace(SECRET, state="closed", state_reason="COMPLETED")
    hidden = project(judge(secret, facts={4321: facts}), FULL, held=True)
    assert hidden.text == hidden.blockers[0].text == HIDDEN and not any(word in raw(hidden) for word in SECRETS)


def test_nothing_to_say_without_an_undone_blocker():
    done, waiting = judge(issue(COMPLETED)), judge(issue(OPEN))
    assert project(done, FULL, held=True) is None
    assert project(replace(done, started=True), FULL, held=False) is None
    assert project(waiting, FULL, held=False) is None  # not started, so there is no warning


def test_item_text_names_a_visible_blocker_with_the_reason_of_the_item():
    cancelled, other = issue(NOT_PLANNED, 6), issue(NOT_PLANNED, 7, "o/other", 8)
    hidden = replace(SECRET, state="closed", state_reason="NOT_PLANNED")
    # The link #5 comes first, but its reason is not the one of the item. #6 is also the mark.
    info = project(judge(issue(OPEN), hidden, other, cancelled, mark=cancelled, mark_event_id=3), FULL, held=True)
    assert info.reason == "blocker_cancelled"
    assert info.text == "o/other#7 was cancelled. Remove or replace the link"
    assert [blocker.number for blocker in info.blockers] == [5, None, 7, 6]
    # The two readings of one issue can disagree. The reason of the item must keep its blocker.
    for link, mark in ((NOT_PLANNED, OPEN), (OPEN, NOT_PLANNED)):
        info = project(judge(issue(link), mark=issue(mark), mark_event_id=3), FULL, held=True)
        assert info.text == "#5 was cancelled. Remove or replace the link"
        assert [(blocker.reason, blocker.text) for blocker in info.blockers] == [("blocker_cancelled", info.text)]


@pytest.mark.parametrize("started", [False, True], ids=["held", "warning"])
@pytest.mark.parametrize("reason", [
    # A merge in another repository is enough, so "merge_not_in_base" cannot be hidden.
    reason for reason, (case, _) in REASONS.items() if isinstance(case, tuple) and reason != "merge_not_in_base"])
def test_hidden_blocker_leaves_no_trace(reason, started):
    state, facts = REASONS[reason][0]
    secret = replace(SECRET, state=state[0], state_reason=state[1])
    text = raw(project(judge(secret, facts={4321: facts}, started=started), FULL, held=not started))
    assert not [secret for secret in SECRETS if secret in text]
    answer = json.loads(text)
    assert answer["text"] == HIDDEN
    assert answer["blockers"] == [{"reason": reason, "text": HIDDEN, "hidden": True}]


def cycle_of(*blockers):
    """Each issue as GitHub named it: one ``Blocker``, or several from different readings."""
    links = [each if isinstance(each, tuple) else (each,) for each in blockers]
    return Cycle(tuple((each[0].repository, each[0].number) for each in links), tuple(map(frozenset, links)))


def test_cycle_with_an_outside_issue_is_cut_for_a_limited_reader():
    cycle = cycle_of(issue(OPEN, 1), SECRET, issue(OPEN, 2))
    cut = raw(project_cycle(cycle, FULL, TARGET))
    assert not [secret for secret in ("secret", "4321") if secret in cut]
    assert json.loads(cut) == {
        "text": "#1, #2 and an issue in another repository wait for each other", "hidden": True,
        "issues": [{"repository": "o/r", "number": n, "url": f"https://github.com/o/r/issues/{n}"} for n in (1, 2)],
    }
    whole = project_cycle(cycle, Reader(FULL.repositories | {SECRET.repository}), TARGET)
    assert whole.text == "#1, secret-owner/secret-name#4321 and #2 wait for each other"
    assert (len(whole.issues), whole.hidden) == (3, False)
    assert project_cycle(cycle_of(issue(OPEN, 1)), FULL, TARGET).text == "#1 waits for itself"
    # The own repository is visible for everyone, but not while its name has two numbers.
    assert raw(project_cycle(cycle, Reader(frozenset()), TARGET)) == cut
    assert json.loads(raw(project_cycle(cycle, Reader(frozenset(), {"o/r": None}), TARGET))) == {
        "text": HIDDEN, "issues": [], "hidden": True}


def test_cycle_hides_an_issue_with_two_repository_numbers():
    """One reading was before the name was taken over, and the target was read without a number."""
    taken = issue(OPEN, 2), issue(OPEN, 2, repository_id=70)
    info = project_cycle(cycle_of(issue(OPEN, 1), taken), FULL, BaseTarget("o/r", None, "main", None))
    assert info.text == "#1 and an issue in another repository wait for each other"


OWN, TEAM, OFF, OTHER = "o/r", "team/one", "team/off", "other/two"  # OWN is the item's repository and has no scope
IDENTITIES = {
    "member": (lambda ids: Principal(ids.user, "member", "session", "api"), {TEAM, OFF, OTHER}),
    "admin": (lambda ids: Principal(ids.user, "admin", "session", "api"), {TEAM, OFF, OTHER}),
    "emergency key": (lambda ids: Principal(ids.user, "admin", "emergency_key", "api"), {TEAM, OFF, OTHER}),
    "emergency key on a read": (lambda ids: "emergency_key", {TEAM, OFF, OTHER}),
    "Supervisor pane": (lambda ids: ids.pane(ids.actor), {OTHER}),
    "Supervisor pane without an owner": (lambda ids: ids.pane(ids.legacy), set()),
    "Supervisor on a read": (lambda ids: ActorReadIdentity(ids.actor, frozenset({2})), {OTHER}),
    "Mail member": (lambda ids: MailAgentSession(team_preset_id=TEAM_ID), {TEAM, OFF}),
    "Mail member without a team": (lambda ids: MailAgentSession(team_preset_id=None), set()),
    "nobody": (lambda ids: None, set()),
}


def stored_name(name, number, conflict=False):
    return GithubRepositoryName(name=name, repository_id=number, conflict=conflict, checked_at=datetime(2026, 12, 24))


class Ids:
    def __init__(self, user, actor, legacy):
        self.user, self.actor, self.legacy = user, actor, legacy

    def pane(self, actor):
        return Principal(self.user, "admin", "supervisor_pane", "supervisor_pane", supervisor_actor_id=actor)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", IDENTITIES)
async def test_each_kind_of_reader(kind, session_maker):  # noqa: F811
    identity, visible = IDENTITIES[kind]
    async with session_maker() as db:
        user = FactoryUser(github_login="owner", display_name="Owner", role="admin")
        db.add(user)
        await db.flush()
        owned, legacy = (MailExternalActor(actor_key=key, display_name=key, token_hash=key, owner_user_id=owner)
                         for key, owner in (("owned", user.id), ("legacy", None)))
        db.add_all([owned, legacy])
        await db.flush()
        db.add(AgentTeamPreset(id=2, name="Second team", supervisor_actor_id=owned.id))
        db.add(AgentTeamPreset(id=3, name="Third team", supervisor_actor_id=legacy.id))
        await db.flush()
        db.add(TeamDirector(preset_id=2, user_id=user.id))
        db.add_all(TeamGithubScope(preset_id=team, repo_owner=owner, repo_name=name, repo_path="/fixture", enabled=on)
                   for team, owner, name, on in ((TEAM_ID, "Team", "One", True), (TEAM_ID, "team", "off", False),
                                                 (2, "other", "Two", True)))
        repositories = (OWN, TEAM, OFF, OTHER)
        db.add_all(stored_name(name, 7 + n) for n, name in enumerate(repositories) if n)
        await db.commit()
        ids = Ids(user.id, owned.id, legacy.id)
        reader = await reader_for(db, identity(ids))
        await db.execute(update(GithubRepositoryName).values(conflict=True))
        await db.commit()
        after_takeover = await reader_for(db, identity(ids))
    blockers = [issue(OPEN, 11 + n, name, 7 + n) for n, name in enumerate(repositories)]
    text = raw(project(judge(*blockers, SECRET), reader, held=True))
    assert {name for name in repositories if f'"{name}"' in text} == {OWN} | visible
    assert after_takeover.repositories == frozenset()
    # Also a signed-in person: the factory can read private repositories of GitHub that this person cannot.
    assert not [secret for secret in ("secret", "4321") if secret in text]


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [None, "somebody", object()], ids=["none", "text", "object"])
async def test_unknown_principal_sees_the_least(identity, session_maker):  # noqa: F811
    async with session_maker() as db:
        db.add(TeamGithubScope(preset_id=TEAM_ID, repo_owner="o", repo_name="other", repo_path="/fixture"))
        await db.commit()
        db.add(stored_name("o/other", 8))
        await db.commit()
        reader = await reader_for(db, identity)
    renamed = issue(OPEN, 6, "o/new-name", 7)  # the item's own repository by GitHub's number
    taken = issue(OPEN, 8, "o/r", 70)  # another repository that has the name now
    unclear = issue(OPEN, 9, "o/perhaps-the-same", None)  # GitHub gave no number, so nobody knows
    info = project(judge(issue(OPEN), issue(OPEN, 7, "o/other", 8), renamed, taken, unclear), reader, held=True)
    assert [(blocker.number, blocker.text) for blocker in info.blockers] == [
        (5, "Waiting for #5"), (None, HIDDEN), (6, "Waiting for #6"), (None, HIDDEN), (None, HIDDEN)]


TAKEN = "acme/taken"  # a scope name
READERS = {
    "person": Principal(1, "member", "session", "api"), "Supervisor": ActorReadIdentity(1, frozenset({TEAM_ID})),
    "Mail member": MailAgentSession(team_preset_id=TEAM_ID)}


async def readers(db, names, identities=READERS):
    """Each reader of a team with two scopes, while the factory knows these names."""
    await db.execute(delete(GithubRepositoryName))
    db.add_all(stored_name(*name) for name in (("o/other", 8), *names))
    await db.commit()
    return {kind: await reader_for(db, identity) for kind, identity in identities.items()}


@pytest.fixture
def two_scopes():
    return [TeamGithubScope(preset_id=TEAM_ID, repo_owner=owner, repo_name=name, repo_path="/fixture")
            for owner, name in (("Acme", "Taken"), ("o", "other"))]


@pytest.mark.asyncio
async def test_repository_that_took_over_a_name_is_hidden(session_maker, two_scopes):  # noqa: F811
    """Only a name with one verified number is shown, and only for the repository with that number."""
    async with session_maker() as db:
        db.add_all(two_scopes)
        for case, names, number, visible in (
                ("never read", [], 9, False),
                ("no number", [(TAKEN, None)], 9, False),
                ("verified", [(TAKEN, 9)], 9, True),
                ("blocker without a number", [(TAKEN, 9)], None, True),
                ("taken, not yet recorded", [(TAKEN, 9)], 70, False),
                ("conflict", [(TAKEN, 9, True)], 70, False)):
            for kind, reader in (await readers(db, names)).items():
                taken = replace(SECRET, repository=TAKEN, repository_id=number)
                text = raw(project(judge(taken, issue(OPEN, 6, "o/other", 8)), reader, held=True))
                assert "o/other#6" in text, (case, kind)
                shown = [word in text for word in ("acme", "taken", "4321", "secret title")]
                assert shown == [visible] * 4, (case, kind)
                others = [issue(OPEN, each, "o/other", 8) for each in (6, 7)]
                cycle = raw(project_cycle(
                    cycle_of(others[0], taken, others[1], replace(taken, number=4322)), reader, TARGET))
                assert [word in cycle for word in ("taken", "4321", "4322")] == [visible] * 3, (case, kind)
                assert visible or (
                    "o/other#6, o/other#7 and an issue in another repository wait for each other") in cycle


@pytest.mark.asyncio
async def test_taken_name_is_not_the_own_repository(session_maker, two_scopes):  # noqa: F811
    async with session_maker() as db:
        db.add_all(two_scopes)
        for case, names, target, blocker, own in (
                ("same number", [], 7, 7, True),
                ("stored number", [("o/r", 7)], None, 7, True),
                ("only names", [], None, 7, True),
                ("other than the stored number", [("o/r", 7)], None, 70, False),
                # The target was read by its name, so it is the new repository too.
                ("taken, not yet recorded", [("o/r", 7)], 70, 70, False),
                ("taken, and a blocker of the old one", [("o/r", 7)], 70, 7, False),
                ("conflict", [("o/r", 7, True)], 70, 70, False),
                ("conflict without numbers", [("o/r", 7, True)], None, None, False)):
            evaluation = judge(replace(SECRET, repository="o/r", repository_id=blocker),
                               target=BaseTarget("O/R", target, "main", None))
            for kind, reader in (await readers(db, names, {**READERS, "shared": None})).items():
                text = raw(project(evaluation, reader, held=True))
                shown = [word in text for word in ("Waiting for #4321", "secret title", "o/r")]
                assert shown == [own] * 3, (case, kind)
                assert own or HIDDEN in text
        # A v4.6 database does not have the table.
        await db.execute(sql("DROP TABLE github_repository_names"))
        assert await reader_for(db, READERS["person"]) == Reader(frozenset())


def test_no_response_model_has_the_raw_hold():
    def models(base):
        for model in base.__subclasses__():
            yield model
            yield from models(model)

    fields = {(model.__name__, name) for model in models(BaseModel) if model.__module__.startswith("app.")
              for field, info in model.model_fields.items() for name in (field, info.alias, info.serialization_alias)}
    assert ("GithubWorkItemResponse", "dispatch_status") in fields and ("WorkProjection", "waiting") in fields
    assert not [model for model, name in fields if name == "dependency_hold"]
