"""DP-D4c: a repository keeps its records when its name changes, and a reused name proves nothing.

Set SYNTH_CITY_TEST_POSTGRES_URL to an isolated, disposable database to run the same tests on PostgreSQL.
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.base import configure_sqlite_connection
from app.models.database import (
    FactoryAuditEvent, GithubRepositoryName, GithubWorkItem, OperationsFinding, TeamGithubScope)
from app.services import factory_audit_service as audit
from app.services.delivery_records import delivery_records
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.instance_identity import install_factory_instance
from app.services.operations_health_service import operations_health_service
from app.services.repository_identity import Aliases, aliases, has_unresolved_record, refresh_names
from tests.agent_teams.test_delivery_records import SCHEDULER, _delete_teams, _fact, _item, _merge, _supersede

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    async with open_store(tmp_path / "names.db") as maker:
        monkeypatch.setattr(operations_health_service, "_session", maker)
        yield maker


@asynccontextmanager
async def open_store(file):
    """One database of one controller."""
    url, schema = os.environ.get("SYNTH_CITY_TEST_POSTGRES_URL", ""), f"names_{uuid4().hex}"
    options = {"connect_args": {"server_settings": {"search_path": schema}}} if url else {}
    engine = create_async_engine(url or f"sqlite+aiosqlite:///{file}", **options)
    if not url:
        event.listen(engine.sync_engine, "connect", lambda connection, _: configure_sqlite_connection(connection))
    try:
        async with engine.begin() as conn:
            if url:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)  # as each start of a controller does
        yield async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    finally:
        if url:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


class GitHub:
    """GitHub's repositories by number. A name in ``moved`` is redirected to its number."""

    def __init__(self, **repositories):
        self.names = {number: name for name, number in repositories.pop("names", {}).items()}
        self.moved, self.asked, self.before_answer = {}, [], None
        self.client = GithubClient(httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(self.answer)), token="fixture")

    def rename(self, number, name):
        self.moved[self.names[number].lower()] = number
        self.names[number] = name

    def create(self, number, name):
        self.moved.pop(name.lower(), None)
        self.names[number] = name

    async def answer(self, request):
        path = request.url.path
        if self.before_answer:
            await self.before_answer()
        if path.startswith("/repositories/"):
            number = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"id": number, "full_name": self.names[number]})
        name = path.removeprefix("/repos/").lower()
        self.asked.append(name)
        if name in self.moved:
            return httpx.Response(301, headers={"location": f"https://api.github.com/repositories/{self.moved[name]}"})
        number = next((number for number, each in self.names.items() if each.lower() == name), None)
        return httpx.Response(200, json={"id": number, "full_name": self.names[number]}) if number else \
            httpx.Response(404)


async def _refresh(store, github, **options):
    github.asked.clear()
    async with store() as db:
        await refresh_names(db, github.client, **options)
    return list(github.asked)


async def _an_hour_later(store):
    async with store.begin() as db:
        await db.execute(update(GithubRepositoryName).values(checked_at=datetime.utcnow() - timedelta(minutes=61)))


async def _aliases(store, repository, number=None):
    async with store() as db:
        return await aliases(db, repository, number)


async def _reported(store, repository, issue, number=None):
    async with store() as db:
        return await has_unresolved_record(db, await aliases(db, repository, number), issue)


async def _findings(store):
    async with store() as db:
        rows = await db.scalars(select(OperationsFinding).where(OperationsFinding.kind == "repository_renamed"))
        return [(row.status, row.detail) for row in rows]


async def test_renamed_repository_is_one_repository(store):
    """The records are under the old name. GitHub's link has the new name."""
    await _merge(store, await _item(store, pull=7), 7)
    await _delete_teams(store)  # before the rename, so only the event still has the name
    await _item(store, number=41, status="dispatched")
    github = GitHub(names={"Acme/App": 1, "acme/other": 2})
    github.rename(1, "New/Name")
    await _refresh(store, github)

    for asked, number in (("New/Name", 1), ("new/name", None), ("acme/app", 1)):
        assert await _aliases(store, asked, number) == Aliases(frozenset({"new/name", "acme/app"}), frozenset())
    found = await _aliases(store, "New/Name", 1)
    async with store() as db:
        records = await delivery_records(db, [(name, 40) for name in found.names])
        current = set((await db.execute(select(TeamGithubScope.repo_owner, GithubWorkItem.issue_number)
                                        .join(TeamGithubScope))).all())
    assert [record.pr_number for each in records.values() for record in each] == [7]
    assert current == {("Acme", 41)}

    github.names.clear()  # deleted, or not visible any more: what is known stays known
    github.moved.clear()
    await _an_hour_later(store)
    assert "acme/app" in await _refresh(store, github)
    assert await _aliases(store, "New/Name", 1) == found


async def test_unresolved_name_with_the_same_issue_number_is_reported(store):
    await _merge(store, await _item(store, pull=7), 7)
    assert await _reported(store, "other/repo", 40, 2)  # never asked
    await _refresh(store, GitHub())
    assert (await _aliases(store, "other/repo", 2)).unresolved >= {"acme/app"}  # GitHub does not show it
    await _delete_teams(store)
    assert await _reported(store, "other/repo", 40, 2)
    await _item(store, number=41, repository="Acme/Second", status="dispatched")  # a work item without any event
    assert await _reported(store, "other/repo", 41, 2)


async def test_unresolved_name_without_that_number_is_ignored(store):
    await _merge(store, await _item(store, pull=7), 7)
    assert not await _reported(store, "other/repo", 41, 2)
    assert not await _reported(store, "acme/app", 40)  # its own records are looked up under its own name


@pytest.mark.parametrize("case", [
    "names a pull request", "is a superseded end", "has no item", "names another repository"])
async def test_redacted_name_needs_exact_evidence(store, case):
    """The ledger redacts a long name with digits. Only the replay key of a delivery fact has the exact name."""
    first, second = (f"acme/customer-application-platform-services-{year}" for year in (2026, 2027))

    async def reported(issue=40):
        return [await _reported(store, name, issue, number) for name, number in (
            (first, 1), (second, 2), ("other/repo", 3))]

    await _merge(store, await _item(store, pull=7, repository=first), 7)
    await _delete_teams(store)
    if case == "has no item":  # an event from before the ledger had item keys
        async with store.begin() as db:
            await db.execute(update(FactoryAuditEvent).values(item_context_key=None))
    github = GitHub(names={first: 1, second: 2, "other/repo": 3})
    await _refresh(store, github)
    assert await reported() == [case == "has no item"] * 3
    item_id = await _item(store, pull=9 if case.startswith("names") else None, repository=second)
    if case == "names a pull request":
        async with store.begin() as db:
            await audit.record_event(db, event_kind="fixture", source="fixture", occurred_at=datetime.utcnow(),
                                     actor=SCHEDULER, item_id=item_id)
    elif case == "names another repository":
        await _fact(store, item_id, "closed_without_delivery", "pr_closed_unmerged", pull=9, repository="other/repo")
    else:
        await _supersede(store, item_id, 9)
    await _delete_teams(store)
    await _refresh(store, github)
    # The new event has only the redacted name, so it can belong to either repository.
    assert await reported() == [True] * 3 and await reported(41) == [False] * 3


async def test_redacted_name_is_known_after_the_delivery(store):
    name = "acme/customer-application-platform-services-2026"
    item_id = await _item(store, pull=7, repository=name)
    await _supersede(store, item_id, 7)
    await _refresh(store, GitHub(names={name: 1}))
    assert await _reported(store, "other/repo", 40, 3)
    await _merge(store, item_id, 7)
    assert not await _reported(store, "other/repo", 40, 3) and not await _reported(store, name, 40, 1)


async def test_reused_name_is_a_conflict(store):
    await _merge(store, await _item(store, pull=7), 7)
    github = GitHub(names={"acme/app": 1})
    await _refresh(store, github)
    github.rename(1, "new/name")
    github.create(9, "acme/app")
    # The link names the new repository. Its number alone shows that the stored records are not its own.
    assert await _aliases(store, "acme/app", 9) == Aliases(frozenset(), frozenset({"acme/app"}))
    await _an_hour_later(store)
    await _refresh(store, github)
    for number in (None, 1, 9):
        assert await _aliases(store, "acme/app", number) == Aliases(frozenset(), frozenset({"acme/app"}))
    assert await _reported(store, "acme/app", 40, 9) and await _reported(store, "new/name", 40, 1)
    github.create(1, "acme/app")  # also when the first number comes back
    await _an_hour_later(store)
    await _refresh(store, github)
    assert (await _aliases(store, "acme/app", 1)).names == frozenset()


@pytest.mark.parametrize("location", [
    "https://example.com/repositories/1", "https://api.github.com.example.com/repositories/1",
    "https://user@api.github.com/repositories/1", "http://api.github.com/repositories/1",
    "https://api.github.com/repositories/1/collaborators", "https://api.github.com/repos/new/name",
    "https://api.github.com/repositories/1?page=2", "/repositories/1", "",
])
async def test_redirect_to_another_host_is_refused(location):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(301, headers={"location": location})

    client = GithubClient(httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(respond)), token="fixture")
    with pytest.raises(GithubClientResponseError):
        await client.resolve_repository("acme", "app")
    assert requests == ["https://api.github.com/repos/acme/app"]  # the token went nowhere else


@pytest.mark.parametrize("second", [
    httpx.Response(200, json={"id": 2, "full_name": "new/name"}),
    httpx.Response(200, json={"id": 1, "full_name": "new/name/more"}),
    httpx.Response(200, json={"id": True, "full_name": "new/name"}),
    httpx.Response(301, headers={"location": "https://api.github.com/repositories/1"}),
], ids=["another number", "no name", "no number", "a second redirect"])
async def test_answer_after_the_redirect_must_be_that_repository(second):
    answers = [httpx.Response(301, headers={"location": "https://api.github.com/repositories/1"}), second]
    client = GithubClient(httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(lambda _: answers.pop(0))), token="fixture")
    with pytest.raises((GithubClientResponseError, httpx.HTTPStatusError)):
        await client.resolve_repository("acme", "app")
    assert answers == []


async def test_only_a_clear_answer_names_a_repository():
    github = GitHub(names={"Acme/App": 1})
    assert await github.client.resolve_repository("acme", "app") == (1, "Acme/App")
    assert await github.client.resolve_repository("acme", "gone") is None
    for owner, repo in (("acme", ".."), ("acme/app", "pulls"), ("", "app"), ("acme", "app?x=1")):
        with pytest.raises(ValueError):
            await github.client.resolve_repository(owner, repo)
    assert github.asked == ["acme/app", "acme/gone"]
    stranger = GithubClient(httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"id": 1, "full_name": "other/repo"}))), token="fixture")
    with pytest.raises(GithubClientResponseError):
        await stranger.resolve_repository("acme", "app")


async def test_rename_opens_a_finding(store):
    await _item(store)
    github = GitHub(names={"Acme/App": 1})
    await _refresh(store, github)
    assert await _findings(store) == []

    async def next_hour():
        await _an_hour_later(store)
        await _refresh(store, github)
        return await _findings(store)

    github.rename(1, "New/Name")
    [(state, detail)] = await next_hour()
    assert state == "open" and "Acme/App" in detail and "New/Name" in detail
    github.create(9, "Acme/App")  # another repository takes the old name: the finding must not close
    [(state, detail)] = await next_hour()
    assert state == "open" and "another repository" in detail
    assert [state for state, _ in await next_hour()] == ["open"]
    github.rename(9, "Third/Name")  # the second repository moves too: the finding names where the name leads
    [(state, detail)] = await next_hour()
    assert "Third/Name" in detail
    await _refresh(store, github)  # no name is due
    assert await _findings(store) == [(state, detail)]

    async with store.begin() as db:
        await db.execute(update(TeamGithubScope).values(repo_owner="New", repo_name="Name"))
    await _refresh(store, github, limit=0)  # closing it needs no request
    assert [state for state, _ in await _findings(store)] == ["resolved"]


async def test_a_conflict_finding_that_was_not_written_opens_in_a_later_round(store, monkeypatch):
    """#2984: the conflict is stored before its finding, so a failed write must not lose the report."""
    await _item(store)
    github = GitHub(names={"acme/app": 1})
    await _refresh(store, github)
    github.rename(1, "new/name")
    github.create(9, "acme/app")
    stage = operations_health_service._stage_finding

    async def fail(db, **finding):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(operations_health_service, "_stage_finding", fail)
    await _an_hour_later(store)
    await _refresh(store, github)
    assert await _findings(store) == []
    monkeypatch.setattr(operations_health_service, "_stage_finding", stage)
    await _refresh(store, github)  # no name is due
    [(state, detail)] = await _findings(store)
    assert state == "open" and "another repository" in detail

    async with store.begin() as db:  # as a person does
        await db.execute(update(OperationsFinding).values(status="resolved"))
    await _refresh(store, github)
    assert [state for state, _ in await _findings(store)] == ["resolved"]
    await _item(store, number=41)  # a scope that someone adds later is affected too
    await _refresh(store, github)
    await _refresh(store, github)
    assert sorted(state for state, _ in await _findings(store)) == ["open", "resolved"]


async def test_names_are_asked_in_turn(store):
    """Never asked, then without a number, then the scopes. Each name again after an hour."""
    for number, name in enumerate(("gone/a", "acme/b", "acme/c"), 1):
        await _merge(store, await _item(store, pull=number, repository=name), number)
    await _delete_teams(store)
    await _item(store, repository="acme/c")
    await _item(store, repository="bad name/x")  # no such name can exist, so it is never asked
    github = GitHub(names={"acme/b": 2, "acme/c": 3})
    assert await _refresh(store, github, limit=2) == ["acme/c", "acme/b"]
    assert await _refresh(store, github, limit=2) == ["gone/a"]
    assert await _refresh(store, github) == []
    await _an_hour_later(store)
    assert await _refresh(store, github) == ["gone/a", "acme/c"]  # acme/b has a number and no scope


async def test_lost_connection_stores_nothing(store):
    await _item(store)
    github = GitHub(names={"acme/app": 1})

    async def fail():
        raise httpx.ConnectError("synthetic")

    github.before_answer = fail
    await _refresh(store, github)
    github.before_answer = None
    assert await _refresh(store, github) == ["acme/app"]


async def test_no_request_runs_in_a_transaction(store):
    await _item(store)
    github, open_during = GitHub(names={"acme/app": 1}), []
    async with store() as db:
        async def look():
            open_during.append(db.in_transaction())

        github.before_answer = look
        await refresh_names(db, github.client)
    assert open_during == [False]
