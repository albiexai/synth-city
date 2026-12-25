"""DP-D4b: what the audit events prove about the pull requests of an issue, also after its team is gone."""
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import AgentTeamPreset, FactoryAuditEvent, GithubWorkItem, TeamGithubScope
from app.services import delivery_records as records
from app.services import factory_audit_service as audit
from app.services.delivery_records import PullOutcome
from app.services.github_client import GithubClient

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

ISSUE = ("acme/app", 40)
SHA, OTHER_SHA = "a" * 40, "b" * 40
JANUARY = datetime(2026, 1, 1)
MERGED = PullOutcome("merged", SHA, JANUARY)
CLOSED = PullOutcome("closed_unmerged", None, None)
SCHEDULER = audit.derive_actor(actor_kind="scheduler", scheduler="github_watcher")


async def _store(path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    @event.listens_for(engine.sync_engine, "connect")
    def pragmas(connection, _):
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture
async def store(tmp_path):
    engine, maker = await _store(tmp_path / "records.db")
    yield maker
    await engine.dispose()


async def _item(store, *, pull=None, number=40, repository="Acme/App", status="completed"):
    async with store.begin() as db:
        preset = AgentTeamPreset(name=f"Team {repository} {number} {pull}")
        db.add(preset)
        await db.flush()
        owner, name = repository.split("/")
        scope = TeamGithubScope(preset_id=preset.id, repo_owner=owner, repo_name=name, repo_path="/fixture")
        db.add(scope)
        await db.flush()
        item = GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="Fixture", issue_type="code",
                              issue_url="https://example.invalid/i", github_updated_at=JANUARY,
                              dispatch_status=status, pr_number=pull)
        db.add(item)
        await db.flush()
        return item.id


async def _delete_teams(store):
    async with store.begin() as db:
        for table in ("github_work_items", "team_github_scopes", "agent_team_presets"):
            await db.execute(text(f"DELETE FROM {table}"))


async def _merge(store, item_id, pull, *, at=None, commit=None, source="watcher"):
    answer = {"number": pull, "merged_at": at and f"{at.isoformat()}Z"}
    async with store.begin() as db:
        fact = await audit.record_merged_delivery(
            db, await db.get(GithubWorkItem, item_id), answer, source=source, confirmed_merge_sha=commit)
        return fact.id


async def _fact(store, item_id, outcome, completion, *, pull=None, fact_source="issue_state",
                repository="Acme/App"):
    async with store.begin() as db:
        await audit.record_delivery_fact(
            db, item_id=item_id, delivery_outcome=outcome, completion_kind=completion, fact_source=fact_source,
            fact_time=None, artifact=pull and f"{repository}/pull/{pull}")


async def _supersede(store, item_id, pull):
    async with store.begin() as db:
        await audit.record_event(
            db, event_kind="stopped_work_item_ended", source="fixture", occurred_at=datetime.utcnow(),
            actor=SCHEDULER, item_id=item_id, after_values={
                "outcome": "superseded", "superseding_pr_number": pull, "merge_commit_sha": OTHER_SHA})


async def _save(store, pull, outcome, repository="acme/app", number=40):
    async with store.begin() as db:
        await records.store_pull_outcome(db, repository, number, pull, outcome)


def _answer(**changes):
    """GitHub's answer for the merged pull request 7."""
    return {"number": 7, "state": "closed", "merged": True, "merged_at": "2026-01-01T00:00:00Z",
            "merge_commit_sha": SHA, "base": {"repo": {"full_name": "Acme/App"}}, **changes}


async def _read(answer):
    def respond(request):
        assert (request.url.path, request.headers["authorization"]) == ("/repos/acme/app/pulls/7", "Bearer fixture")
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://api.github.com") as http:
        return await records.read_pull_outcome(GithubClient(http=http, token=""), "acme/app", 7, token="fixture")


async def _stored(store):
    async with store() as db:
        return (await db.scalars(select(FactoryAuditEvent).where(
            FactoryAuditEvent.event_kind == "delivery_commit"))).all()


async def _delivered(store, issue=ISSUE):
    async with store() as db:
        return (await records.delivery_records(db, [issue]))[issue]


async def _candidates(store, issue=ISSUE):
    async with store() as db:
        return (await records.candidate_pulls(db, [issue]))[issue]


async def _closed(store, issue=ISSUE):
    async with store() as db:
        return (await records.closed_pulls(db, [issue]))[issue]


async def test_record_survives_the_deletion_of_its_team(store):
    item_id = await _item(store, pull=7)
    fact_id = await _merge(store, item_id, 7, at=JANUARY, commit=SHA)
    await _supersede(store, item_id, 9)
    await _merge(store, await _item(store, pull=9, number=41), 9, at=JANUARY)
    await _delete_teams(store)
    for _ in range(2):
        superseded, merged = await _delivered(store, ("Acme/App", 40))
        assert (merged.event_id, merged.repository, merged.issue_number, merged.pr_number) == (fact_id, *ISSUE, 7)
        assert (merged.merge_commit_sha, merged.merged_at, merged.superseded) == (SHA, JANUARY, False)
        assert (superseded.pr_number, superseded.merge_commit_sha, superseded.superseded) == (9, OTHER_SHA, True)
        assert await _candidates(store) == frozenset()
        # The outcome of the superseding pull request does not turn the superseded end into a delivery.
        await _save(store, 9, PullOutcome("merged", OTHER_SHA, JANUARY + timedelta(days=1)))


async def test_repositories_with_the_same_redacted_name_stay_apart(store):
    """The ledger redacts a long name with digits, so its facts can belong to either of these two repositories."""
    first, second = (f"acme/customer-application-platform-services-{year}" for year in (2026, 2027))
    item_id = await _item(store, pull=7, repository=first)
    await _merge(store, item_id, 7, at=JANUARY, commit=SHA)
    await _supersede(store, item_id, 9)
    await _delete_teams(store)
    for repository in (first, second):
        assert await _delivered(store, (repository, 40)) == ()
        assert await _candidates(store, (repository, 40)) == {7, 9}
    # The second repository has an unrelated merged pull request 7. That it is merged proves nothing for the issue.
    for repository, pull, outcome in ((first, 7, MERGED), (first, 9, MERGED), (second, 7, MERGED), (second, 9, CLOSED)):
        await _save(store, pull, outcome, repository)
    assert await _delivered(store, (second, 40)) == () and await _candidates(store, (second, 40)) == {7}
    assert await _delivered(store, (first, 40)) == () and await _candidates(store, (first, 40)) == {7, 9}
    assert await _closed(store, (first, 40)) == frozenset() and await _closed(store, (second, 40)) == {9}
    # A current work item has the full name, so it links the issue to its pull request.
    await _item(store, pull=7, repository=first)
    record, = await _delivered(store, (first, 40))
    assert (record.pr_number, record.merge_commit_sha, record.superseded) == (7, SHA, False)
    await _item(store, pull=9, repository=first)
    assert {(each.pr_number, each.superseded) for each in await _delivered(store, (first, 40))} == {
        (7, False), (9, True)}
    assert await _candidates(store, (first, 40)) == frozenset()
    assert await _delivered(store, (second, 40)) == () and await _candidates(store, (second, 40)) == {7}


async def test_v461_pull_facts_without_a_commit_are_completed(store):
    item_id = await _item(store, pull=7)
    await _merge(store, item_id, 7, at=JANUARY)
    async with store.begin() as db:
        scope = (await db.scalars(select(TeamGithubScope))).one()
        due, = await audit.due_pull_facts(db, scope.id, repository="Acme/App", after=0, limit=5)
        facts = await audit.record_pull_request_facts(db, scope_id=scope.id, due=due, pull={"additions": 3})
        before = (facts.id, dict(facts.after_values), facts.context_snapshot)
    record, = await _delivered(store)
    assert record.merge_commit_sha is None and await _candidates(store) == frozenset()
    await _save(store, 7, MERGED)
    completed, = await _delivered(store)
    assert (completed.event_id, completed.merge_commit_sha) == (record.event_id, SHA)
    async with store() as db:
        facts = await db.get(FactoryAuditEvent, before[0])
        assert (facts.id, facts.after_values, facts.context_snapshot) == before


@pytest.mark.parametrize(("merges", "newest_first"), [
    pytest.param([(1, 1), (2, 2)], [2, 1], id="both merge times"),
    pytest.param([(1, 2), (2, 1)], [1, 2], id="an older merge that was observed later"),
    pytest.param([(1, None), (2, 1)], [1, 2], id="one unknown, observed after the other merge"),
    pytest.param([(1, None), (2, 40_000)], [2, 1], id="one unknown, observed before the other merge"),
    pytest.param([(1, None), (2, None), (1, None)], [2, 1], id="a repeated observation is not a new merge"),
])
async def test_newest_delivery(store, merges, newest_first):
    item_id = await _item(store, pull=1)
    for step, (pull, day) in enumerate(merges):
        await _merge(store, item_id, pull, at=day and JANUARY + timedelta(days=day), source=f"observer {step}")
    # A real delivery wins over a superseded end for the same pull request.
    await _supersede(store, item_id, 1)
    delivered = await _delivered(store)
    assert [record.pr_number for record in delivered] == newest_first
    assert not any(record.superseded for record in delivered)


@pytest.mark.parametrize("deleted", [False, True])
async def test_closed_unproven_item_leaves_a_candidate(store, deleted):
    item_id = await _item(store, pull=7)
    await _fact(store, item_id, "unknown", "closed_unproven")
    async with store.begin() as db:  # a retry forgets the pull request of the attempt before
        (await db.get(GithubWorkItem, item_id)).pr_number = None
    if deleted:
        await _delete_teams(store)
    # Only the current row of this item names a pull request.
    await _item(store, pull=8, status="escalated")
    assert await _candidates(store) == {7, 8} and await _delivered(store) == ()
    # Read as merged, it is no candidate any more. Then it must be a delivery of the issue.
    await _save(store, 7, MERGED)
    record, = await _delivered(store)
    assert (record.pr_number, record.merge_commit_sha, record.merged_at, record.superseded) == (7, SHA, JANUARY, False)
    assert await _candidates(store) == {8}


async def test_closed_unmerged_pull_is_no_candidate(store):
    for pull in (5, 6, 7, 8):
        await _fact(store, await _item(store, pull=pull), "unknown", "closed_unproven")
    closed, design = await _item(store), await _item(store)
    await _fact(store, closed, "closed_without_delivery", "pr_closed_unmerged", pull=5)
    await _save(store, 6, CLOSED)
    await _fact(store, design, "delivered", "design_artifact_accepted", pull=7, fact_source="operator_declaration")
    # An accepted design settles its own pull request, in this repository and for its own issue only.
    await _fact(store, design, "delivered", "design_artifact_accepted", pull=8, fact_source="operator_declaration",
                repository="Acme/Other")
    await _fact(store, await _item(store, pull=7, number=41), "unknown", "closed_unproven")
    assert await _candidates(store) == {8} and await _candidates(store, ("acme/app", 41)) == {7}
    assert await _delivered(store) == ()
    # A closed pull request can reopen, so the caller can ask which ones to read again before it depends on them. The
    # accepted design does not depend on its pull request. For the other issue, that one is only closed.
    await _save(store, 7, CLOSED)
    assert await _closed(store) == {5, 6} and await _closed(store, ("acme/app", 41)) == {7}
    await _save(store, 5, MERGED)
    assert await _closed(store) == {6} and [record.pr_number for record in await _delivered(store)] == [5]


@pytest.mark.parametrize("outcomes", [
    pytest.param((CLOSED, MERGED), id="closed, then merged"), pytest.param((MERGED, CLOSED), id="merged, then closed"),
])
async def test_a_merge_wins_over_a_close(store, tmp_path, outcomes):
    await _fact(store, await _item(store, pull=7), "unknown", "closed_unproven")
    for outcome in outcomes:
        await _save(store, 7, outcome)
        assert await _candidates(store) == frozenset()
        assert await _closed(store) == ({7} if outcomes[0] is outcome is CLOSED else frozenset())
    engine, restarted = await _store(tmp_path / "records.db")
    for reader in (store, restarted):
        record, = await _delivered(reader)
        assert (record.pr_number, record.merge_commit_sha, record.merged_at) == (7, SHA, JANUARY)
        assert await _candidates(reader) == await _closed(reader) == frozenset()
    await engine.dispose()


@pytest.mark.parametrize(("answer", "outcome"), [
    pytest.param(_answer(), MERGED, id="merged"),
    # GitHub keeps the commit of its last test merge on a pull request that was closed without a merge.
    pytest.param(_answer(merged=False, merged_at=None), CLOSED, id="closed without a merge"),
])
async def test_read_outcome_settles_its_candidate(store, tmp_path, answer, outcome):
    await _fact(store, await _item(store, pull=7), "unknown", "closed_unproven")
    assert await _read(answer) == outcome
    assert await _stored(store) == [] and await _candidates(store) == {7}
    await _save(store, 7, await _read(answer))
    await _delete_teams(store)
    engine, restarted = await _store(tmp_path / "records.db")
    for reader in (store, store, restarted):
        assert await _candidates(reader) == frozenset()
        assert [(each.pr_number, each.merge_commit_sha, each.merged_at) for each in await _delivered(reader)] == (
            [(7, SHA, JANUARY)] if outcome is MERGED else [])
    await engine.dispose()


async def test_unreadable_and_open_are_not_stored(store):
    await _fact(store, await _item(store, pull=7), "unknown", "closed_unproven")
    closed = {"merged": False, "merged_at": None}
    without_time = _answer(merged=False)
    del without_time["merged_at"]
    unreadable = {
        "another pull request": _answer(number=8),
        "a number that is not an integer": _answer(number=7.0),
        "another repository": _answer(base={"repo": {"full_name": "Acme/Other"}}),
        "another repository, closed": _answer(base={"repo": {"full_name": "Acme/Other"}}, **closed),
        "no repository": _answer(base={"repo": None}),
        "no base": _answer(base=None),
        "merged is not true": _answer(merged=1),
        "merged is not known": _answer(merged=None),
        "merged without a time": _answer(merged_at=None),
        "merged at an unreadable time": _answer(merged_at="yesterday"),
        "merged without a commit": _answer(merge_commit_sha=None),
        "merged with a short commit": _answer(merge_commit_sha=SHA[:12]),
        "merged and open": _answer(state="open"),
        "closed, merged is not known": _answer(merged=None, merged_at=None),
        "closed, not merged, with a merge time": _answer(merged=False),
        "closed, without the merge time field": without_time,
        "an unknown state": _answer(state="locked", **closed),
        "not found": httpx.Response(404, json={"message": "Not Found"}),
        "a renamed repository": httpx.Response(301, json={}, headers={"location": "https://api.github.com/x"}),
        "a server error": httpx.Response(502),
        "no JSON": httpx.Response(200, text="<html>"),
        "a list": httpx.Response(200, json=[_answer()]),
        "no connection": httpx.ConnectError("refused"),
        "a rate limit": httpx.Response(403, json={}, headers={"retry-after": "60"}),  # the last one: it stops the token
    }
    outcomes = {name: await _read(answer) for name, answer in unreadable.items()}
    assert {name: each for name, each in outcomes.items() if each != PullOutcome("unreadable", None, None)} == {}
    outcomes["incomplete: no commit"] = PullOutcome("merged", None, JANUARY)
    outcomes["incomplete: a short commit"] = PullOutcome("merged", SHA[:12], JANUARY)
    outcomes["incomplete: no time"] = PullOutcome("merged", SHA, None)
    outcomes["open"] = PullOutcome("open", None, None)
    for name, outcome in outcomes.items():
        await _save(store, 7, outcome)
        assert await _stored(store) == [], name
    assert await _candidates(store) == {7} and await _delivered(store) == ()
    # An event with another identity than the two final ones says nothing, also not that the issue has a pull request 9.
    async with store.begin() as db:
        for identity in ("acme/app/pull/9", "acme/app/pull/9/open"):
            await audit.record_event(
                db, event_kind="delivery_commit", source="fixture", occurred_at=JANUARY, actor=SCHEDULER,
                operation_id=f"delivery_commit:{identity}", after_values={"outcome": "merged"}, context_snapshot={
                    "repo_owner": "acme", "repo_name": "app", "issue_number": 40, "pr_number": 9})
    assert await _candidates(store) == {7} and await _delivered(store) == ()


async def test_open_pull_does_not_show_its_test_merge():
    assert await _read(_answer(state="open", merged=False, merged_at=None)) == PullOutcome("open", None, None)


async def test_outcome_is_stored_once(store, monkeypatch):
    for number in (40, 41):
        await _fact(store, await _item(store, pull=7, number=number), "unknown", "closed_unproven")
    find = audit.find_by_operation

    async def lose_the_race(db, key):
        found = await find(db, key)
        monkeypatch.setattr(audit, "find_by_operation", find)
        await _save(store, 7, MERGED)
        return found

    # Another writer commits the first event between the lookup and the insert. The loser gets an error, not a copy.
    monkeypatch.setattr(audit, "find_by_operation", lose_the_race)
    with pytest.raises(IntegrityError):
        await _save(store, 7, MERGED)
    first, = await _stored(store)
    assert first.operation_id == "delivery_commit:acme/app/pull/7/merged"
    # A repeat, also with GitHub's spelling, in one transaction, or for another issue of the pull request.
    async with store.begin() as db:
        for repository, number in (("Acme/App", 40), ("acme/app", 40), ("acme/app", 41)):
            await records.store_pull_outcome(db, repository, number, 7, MERGED)
    # A merge is final, so a second one with another commit is a conflict that the caller sees. The first one stays.
    with pytest.raises(audit.ReplayConflictError):
        await _save(store, 7, PullOutcome("merged", OTHER_SHA, JANUARY))
    assert [each.id for each in await _stored(store)] == [first.id]
    for number in (40, 41):
        record, = await _delivered(store, ("acme/app", number))
        assert (record.pr_number, record.merge_commit_sha, record.merged_at) == (7, SHA, JANUARY)
    for _ in range(2):
        await _save(store, 7, CLOSED)
    assert [each.operation_id for each in await _stored(store)] == [
        "delivery_commit:acme/app/pull/7/merged", "delivery_commit:acme/app/pull/7/closed_unmerged"]


async def test_issue_without_a_factory_pull_has_none(store):
    await _fact(store, await _item(store), "unknown", "closed_unproven")
    await _fact(store, await _item(store, pull=7, repository="Acme/Other"), "unknown", "closed_unproven")
    await _fact(store, await _item(store, pull=8, number=41), "unknown", "closed_unproven")
    assert await _candidates(store) == frozenset() and await _delivered(store) == ()


async def test_index_sees_an_event_added_later(store, tmp_path, monkeypatch):
    item_id = await _item(store, pull=7)
    await _fact(store, item_id, "unknown", "closed_unproven")
    assert await _candidates(store) == {7}
    await _merge(store, item_id, 7, at=JANUARY)
    assert await _candidates(store) == frozenset() and len(await _delivered(store)) == 1
    # Another database has its own index, also a changed copy that ends with the same event.
    await _save(store, 5, CLOSED)
    async with store() as db:
        await db.execute(text("VACUUM INTO :path"), {"path": str(tmp_path / "copy.db")})
    engine, copy = await _store(tmp_path / "copy.db")
    async with copy.begin() as db:
        await db.execute(text("DELETE FROM factory_audit_events WHERE delivery_outcome = 'delivered'"))
    assert len(await _delivered(store)) == 1
    assert await _delivered(copy) == () and await _candidates(copy) == {7}
    await engine.dispose()
    # With concurrent writers, as on PostgreSQL, events with lower ids can be committed after one with a higher id.
    monkeypatch.setattr(records, "_ONE_WRITER_DIALECTS", ())
    engine, late = await _store(tmp_path / "late.db")
    open_item, merged_item = await _item(late, pull=7), await _item(late, pull=9)
    await _save(late, 5, CLOSED)
    async with late.begin() as db:
        await db.execute(text("UPDATE factory_audit_events SET id = 1000"))
    assert await _delivered(late) == () and await _candidates(late) == {7, 9}
    await _fact(late, open_item, "unknown", "closed_unproven")
    await _merge(late, merged_item, 9, at=JANUARY)
    async with late.begin() as db:
        await db.execute(text("UPDATE factory_audit_events SET id = id - 900 WHERE id > 1000"))
    await _delete_teams(late)
    fresh_engine, fresh = await _store(tmp_path / "late.db")
    for reader in (late, fresh):
        assert [record.pr_number for record in await _delivered(reader)] == [9]
        assert await _candidates(reader) == {7}
    # A lower event that the index read before its writer rolled back must go too.
    async with late.begin() as db:
        await db.execute(text("DELETE FROM factory_audit_events WHERE delivery_outcome = 'delivered'"))
    assert await _delivered(late) == ()
    await engine.dispose()
    await fresh_engine.dispose()


@pytest.mark.parametrize("read_before_reuse", [False, True])
@pytest.mark.parametrize("interleaved", [False, True])
async def test_rolled_back_event_does_not_hide_a_later_one(store, monkeypatch, interleaved, read_before_reuse):
    for pull in (7, 8):  # an outcome alone does not link a pull request to the issue
        await _item(store, pull=pull)
    await _save(store, 1, CLOSED)
    assert await _delivered(store) == ()
    if interleaved:
        # The second reader starts first. While it reads, the writer puts its own open event into the index.
        await _save(store, 2, CLOSED)
    async with store() as writer:
        await records.store_pull_outcome(writer, *ISSUE, 7, MERGED)
        read, started = records._read_after, False

        async def read_slowly(*args):
            nonlocal started
            rows = await read(*args)
            if not started:
                started = True
                assert len((await records.delivery_records(writer, [ISSUE]))[ISSUE]) == 1
            return rows

        monkeypatch.setattr(records, "_read_after", read_slowly)
        if interleaved:
            assert await _delivered(store) == ()
        else:
            assert len((await records.delivery_records(writer, [ISSUE]))[ISSUE]) == 1
        await writer.rollback()
    if read_before_reuse:
        assert await _delivered(store) == ()
    # SQLite gives the id of the event that was rolled back to this one.
    await _save(store, 8, MERGED)
    assert [record.pr_number for record in await _delivered(store)] == [8]
