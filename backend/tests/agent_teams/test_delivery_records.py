"""DP-D4b: what the audit events prove about the pull requests of an issue, also after its team is gone."""
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.database import AgentTeamPreset, FactoryAuditEvent, GithubWorkItem, TeamGithubScope
from app.services import delivery_records as records
from app.services import factory_audit_service as audit
from app.services.delivery_records import PullOutcome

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


async def _outcome(db, pull, outcome, repository="acme/app"):
    """The event that DP-D4b2 (#2830) writes after it read a pull request."""
    owner, name = repository.split("/")
    artifact = f"{repository}/pull/{pull}"
    await audit.record_event(
        db, event_kind="delivery_commit", source="fixture", occurred_at=datetime.utcnow(), actor=SCHEDULER,
        fact_time=outcome.merged_at, operation_id=f"delivery_commit:{artifact}", after_values={"outcome": outcome.state},
        context_snapshot={"repo_owner": owner, "repo_name": name, "issue_number": 40, "pr_number": pull,
                          "artifact": artifact, "merge_commit_sha": outcome.merge_commit_sha})


async def _save(store, pull, outcome, repository="acme/app"):
    async with store.begin() as db:
        await _outcome(db, pull, outcome, repository)


async def _delivered(store, issue=ISSUE):
    async with store() as db:
        return (await records.delivery_records(db, [issue]))[issue]


async def _candidates(store, issue=ISSUE):
    async with store() as db:
        return (await records.candidate_pulls(db, [issue]))[issue]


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
    await _save(store, 1, CLOSED)
    assert await _delivered(store) == ()
    if interleaved:
        # The second reader starts first. While it reads, the writer puts its own open event into the index.
        await _save(store, 2, CLOSED)
    async with store() as writer:
        await _outcome(writer, 7, MERGED)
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
