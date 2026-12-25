"""What the factory knows about the pull requests of an issue: its deliveries, and the outcomes nobody has read yet.

The audit events outlive the team, the scope and the work item, so they are the source. Each pull request that the
factory names for an issue is exactly one of: a merged delivery, known without a delivery, or a candidate to read.
A merge is final. A close is not, because the pull request can reopen: ``closed_pulls`` names those to read again.
Reading a pull request from GitHub and storing its outcome are two steps, so no request runs in a transaction.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from typing import Literal
from weakref import WeakKeyDictionary

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import FactoryAuditEvent, GithubWorkItem, TeamGithubScope
from app.services import factory_audit_service as audit
from app.services.campaign_progress_service import IssueKey
from app.services.github_client import GithubClient, GithubClientResponseError, is_repository_name

OUTCOME_KIND = "delivery_commit"
_ENDED_KIND = "stopped_work_item_ended"
_FINAL = ("merged", "closed_unmerged")  # the outcomes that are stored
_ONE_WRITER_DIALECTS = ("sqlite",)  # here events are committed in the order of their ids
_PullKey = tuple[str, int]  # the repository and the pull request number


@dataclass(frozen=True)
class DeliveryRecord:
    event_id: int
    repository: str
    issue_number: int
    pr_number: int
    merge_commit_sha: str | None
    merged_at: datetime | None
    observed_at: datetime
    superseded: bool


@dataclass(frozen=True)
class PullOutcome:
    state: Literal["merged", "closed_unmerged", "open", "unreadable"]
    merge_commit_sha: str | None
    merged_at: datetime | None


@dataclass(frozen=True)
class PullFacts:
    """The factory's pull requests for one issue. Each is in at most one of the records, candidates and closed ones."""

    records: tuple[DeliveryRecord, ...]  # the newest first
    candidates: frozenset[int]  # without a known outcome, or with reports of two different merges
    unlinked: frozenset[int]  # the candidates that are merged, but that no exact record links to the issue
    undecided: frozenset[int]  # the candidates that can be the newest merge, so that no record decides
    closed: frozenset[int]  # seen closed without a merge, which can be out of date


@dataclass(frozen=True)
class _Proof:
    """One event that reports a merge, or a stored outcome."""

    event_id: int
    observed_at: datetime
    merge_commit_sha: str | None
    merged_at: datetime | None


@dataclass
class _Index:
    """The facts of one database's events up to ``last``. Applying an event twice changes nothing.

    ``outcomes`` and ``read_for`` have the exact repository. The other facts have the name that the ledger stores.
    """

    last: tuple | None = None
    seen: frozenset[int] = frozenset()  # the ids up to ``last``, only where writers are concurrent
    named: dict[IssueKey, set[int]] = field(default_factory=lambda: defaultdict(set))
    merged: dict[_PullKey, dict[int, _Proof]] = field(default_factory=lambda: defaultdict(dict))
    superseded: dict[IssueKey, dict[int, dict[int, _Proof]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(dict)))
    closed: set[_PullKey] = field(default_factory=set)
    accepted_designs: set[tuple[IssueKey, int]] = field(default_factory=set)
    outcomes: dict[_PullKey, tuple[str, _Proof]] = field(default_factory=dict)
    read_for: dict[IssueKey, set[int]] = field(default_factory=lambda: defaultdict(set))
    # Only for a redacted name: the work items behind it, and the exact names that the delivery facts of an item have.
    redacted: dict[IssueKey, set[str | None]] = field(default_factory=lambda: defaultdict(set))
    exact: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


_INDEXES: WeakKeyDictionary = WeakKeyDictionary()  # one index for each database engine


@lru_cache(maxsize=4096)
def _stored_name(repository: str) -> str:
    """The ledger redacts text that looks like a secret, also in a long repository name with digits."""
    return "/".join(audit.sanitize_text(part) for part in repository.lower().split("/", 1))


def _exact_name(replay_key: str | None, stored: str) -> str | None:
    """The repository in the replay key of a delivery fact, which is not redacted. It must fit the stored name."""
    match = re.search(r":([^/:|]+/[^/:|]+)/pull/[1-9][0-9]*:", replay_key or "")
    return match[1].lower() if match and _stored_name(match[1]) == stored else None


def _pull_of(artifact: str | None) -> _PullKey | None:
    match = re.fullmatch(r"([^/]+/[^/]+)/pull/([1-9][0-9]*)", artifact or "")
    return (match[1].lower(), int(match[2])) if match else None


async def _read_after(db: AsyncSession, after: int, newest: int) -> tuple[list, list]:
    """The pull requests that the snapshots name, and the facts about them. No join: parents can be deleted."""
    event, snapshot = FactoryAuditEvent, FactoryAuditEvent.context_snapshot
    part = and_(event.id > after, event.id <= newest)
    names = (await db.execute(select(
        snapshot["repo_owner"].as_string().label("owner"), snapshot["repo_name"].as_string().label("name"),
        snapshot["issue_number"].as_integer().label("issue"), snapshot["pr_number"].as_integer().label("pull"),
        event.item_context_key.label("item"),
    ).where(part, event.event_kind != OUTCOME_KIND, snapshot["issue_number"].as_integer() > 0,
            snapshot["pr_number"].as_integer() > 0).distinct())).all()
    facts = (await db.execute(select(
        event.id, event.event_kind, event.occurred_at, event.fact_time, event.fact_source, event.delivery_outcome,
        event.replay_key, event.item_context_key.label("item"), snapshot.label("snapshot"), event.after_values,
    ).where(part, or_(
        and_(event.event_kind == "delivery_evidence",
             event.delivery_outcome.in_(("delivered", "closed_without_delivery"))),
        event.event_kind.in_((_ENDED_KIND, OUTCOME_KIND)))))).all()
    return names, facts


def _apply(index: _Index, names: list, facts: list) -> None:
    for row in names:
        if row.owner and row.name:
            issue = _stored_name(f"{row.owner}/{row.name}"), row.issue
            index.named[issue].add(row.pull)
            if not is_repository_name(issue[0]):
                index.redacted[issue].add(row.item)
    for row in facts:
        snapshot = row.snapshot or {}
        owner, name, number = (snapshot.get(key) for key in ("repo_owner", "repo_name", "issue_number"))
        if not (owner and name and number):
            continue
        proof = _Proof(row.id, row.occurred_at, snapshot.get("merge_commit_sha"), row.fact_time)
        if row.event_kind == OUTCOME_KIND:
            # The replay key is not redacted, so it alone names the exact pull request.
            artifact, _, state = (row.replay_key or "").split("|")[0].removeprefix(f"{OUTCOME_KIND}:").rpartition("/")
            pull = _pull_of(artifact)
            if pull is not None and state in _FINAL:
                if state == "merged" or pull not in index.outcomes:  # a merge wins over a close, in either order
                    index.outcomes[pull] = state, proof
                index.read_for[pull[0], number].add(pull[1])
            continue
        issue = _stored_name(f"{owner}/{name}"), number
        if not is_repository_name(issue[0]):
            index.redacted[issue].add(row.item)
            if row.item and (exact := _exact_name(row.replay_key, issue[0])):
                index.exact[row.item].add(exact)
        if row.event_kind == _ENDED_KIND:
            values = row.after_values or {}
            number = values.get("superseding_pr_number")
            if values.get("outcome") == "superseded" and number:
                index.superseded[issue][number][row.id] = replace(
                    proof, merge_commit_sha=values.get("merge_commit_sha"), merged_at=None)
            continue
        pull = _pull_of(snapshot.get("artifact"))
        if pull is None or pull[0] != issue[0]:
            continue
        if row.fact_source == "github_pull_request_merged":
            index.named[issue].add(pull[1])
            index.merged[pull][row.id] = proof
        elif row.delivery_outcome == "closed_without_delivery":
            index.closed.add(pull)
        else:
            index.accepted_designs.add((issue, pull[1]))


async def _current_index(db: AsyncSession) -> _Index:
    """Add the events that the index does not have. The caller must use the result before it awaits anything."""
    event = FactoryAuditEvent
    mark = select(event.id, event.recorded_at, event.event_kind, event.operation_id)
    engine = db.get_bind().engine
    while True:
        index = _INDEXES.setdefault(engine, _Index())
        last, after = index.last, index.last[0] if index.last else 0
        found = (await db.execute(mark.where(event.id == after))).one_or_none() if last else None
        newest = (await db.execute(mark.order_by(event.id.desc()).limit(1))).one_or_none()
        # SQLite gives the id of an event that was rolled back to the next one. If the last known event is not there
        # any more, or is another one, the index holds an event that never was committed.
        stale = last is not None and (found is None or tuple(found) != last)
        visible = index.seen
        if newest is not None and not stale and engine.dialect.name not in _ONE_WRITER_DIALECTS:
            # With concurrent writers, a lower id can be committed after a higher one. Compare the ids, and read again
            # from the lowest new one. The ids come before the events, so an event between the two reads stays new.
            visible = frozenset((await db.scalars(select(event.id).where(event.id <= newest.id))).all())
            stale = not index.seen <= visible
            after = min(visible - index.seen, default=after + 1) - 1
        rows = await _read_after(db, after, newest.id) if newest is not None and not stale else None
        # Every change makes a new ``last``. So this is false if another session changed the index meanwhile, also with
        # events that it has not committed.
        if _INDEXES.get(engine) is not index or index.last is not last:
            continue
        if stale:
            _INDEXES[engine] = _Index()
        elif rows is None:
            return index
        else:
            _apply(index, *rows)
            index.last, index.seen = tuple(newest), visible
            return index


async def recorded_issues(db: AsyncSession) -> frozenset[IssueKey]:
    """Every issue that has a factory pull request in the ledger, under the name it had then.

    A redacted name stays when an event under it has no exact name. Two repositories can have it, so it proves nothing.
    """
    index = await _current_index(db)
    result = (index.named.keys() | index.superseded.keys() | index.read_for.keys()) - index.redacted.keys()
    for (stored, number), items in index.redacted.items():
        for item in items:
            result |= {(name, number) for name in index.exact.get(item) or {stored}}
    return frozenset(result)


async def _current_pulls(db: AsyncSession, issues: Collection[IssueKey]) -> dict[IssueKey, set[int]]:
    """The pull requests that current work items name. An item can name one before any event does."""
    rows = (await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
               GithubWorkItem.pr_number)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(GithubWorkItem.pr_number > 0,
               GithubWorkItem.issue_number.in_({number for _, number in issues})))).all()
    result = defaultdict(set)
    for row in rows:
        result[f"{row.repo_owner}/{row.repo_name}".lower(), row.issue_number].add(row.pr_number)
    return result


def _record(issue: IssueKey, pull: int, proofs: list[_Proof], *, superseded: bool) -> DeliveryRecord:
    """One record for all reports of a merge. The first report counts, and the others only fill what it lacks."""
    return DeliveryRecord(
        proofs[0].event_id, *issue, pull,
        next((each.merge_commit_sha for each in proofs if each.merge_commit_sha), None),
        next((each.merged_at for each in proofs if each.merged_at), None), proofs[0].observed_at, superseded)


def _settle(
    index: _Index, issue: IssueKey, names: Collection[str], current: Mapping[IssueKey, set[int]],
    read: Mapping[_PullKey, PullOutcome],
) -> PullFacts:
    """Put each pull request of the issue in at most one group. One that was accepted as a design is in none."""
    number = issue[1]
    seen, linked, exact = set(), set(), set()
    delivered, ended = defaultdict(list), defaultdict(list)
    for name in sorted(names):
        stored = _stored_name(name), number
        own = index.named.get(stored, set()) | current.get((name, number), set())
        ends = index.superseded.get(stored, {})
        # A stored outcome names the issue for which it was read. That can come from a redacted record, or from a name
        # that does not count for this repository any more. So it adds a pull request, but it is no link to the issue.
        seen |= own | ends.keys() | index.read_for.get((name, number), set())
        linked |= current.get((name, number), set())
        for pull in ends:
            ended[pull] += []
        # Two repositories can have the same redacted name. Then the ledger's facts can belong to the other one: they
        # name pull requests to read, but they prove nothing. Only a current row has the full name, so only it links
        # the issue to a pull request that was read as merged. Without that link the pull request stays a candidate.
        if stored[0] != name:
            continue
        exact.add(name)
        linked |= own | ends.keys()
        for pull in own:
            delivered[pull] += index.merged.get((name, pull), {}).values()
        for pull, proofs in ends.items():
            ended[pull] += proofs.values()
    # A pull request has one merge. So all its reports in this repository must have the same commit, also those that
    # prove nothing for this issue. If two of them disagree, one is wrong, and nobody can say which.
    reports = {pull: [proof for name in exact for proof in index.merged.get((name, pull), {}).values()]
               for pull in seen}
    for (name, _), ends in index.superseded.items():
        for pull in ends.keys() & seen if name in exact else ():
            reports[pull] += ends[pull].values()
    records, candidates, unlinked, undecided, closed = [], set(), {}, set(), set()
    for pull in seen:
        outcomes = [index.outcomes[name, pull] for name in sorted(names) if (name, pull) in index.outcomes]
        outcomes += [(read[name, pull].state, _Proof(index.last[0] + 1 if index.last else 1, datetime.utcnow(),
                                                     read[name, pull].merge_commit_sha, read[name, pull].merged_at))
                     for name in sorted(names) if (name, pull) in read]
        merges = [proof for state, proof in outcomes if state == "merged"]
        # A real delivery wins over a superseded end for the same pull request.
        proofs = sorted(delivered[pull] or ended.get(pull, []), key=lambda each: each.event_id)
        proofs += merges if pull in linked else []
        if len({each.merge_commit_sha for each in reports[pull] + merges if each.merge_commit_sha}) > 1:
            candidates.add(pull)
            undecided.add(pull)
        elif proofs:
            records.append(_record(issue, pull, proofs, superseded=not delivered[pull] and pull in ended))
        elif merges:
            candidates.add(pull)
            unlinked[pull] = max(each.merged_at or each.observed_at for each in merges)
        elif any(((name, number), pull) in index.accepted_designs for name in exact):
            continue
        elif (any((name, pull) in index.closed for name in exact)
              or any(state == "closed_unmerged" for state, _ in outcomes)):
            closed.add(pull)
        else:
            candidates.add(pull)
    records.sort(key=lambda each: (each.merged_at or each.observed_at, each.event_id), reverse=True)
    # A merge without a link does not deliver the issue. But if it can be newer than every record, an older record must
    # not decide in its place. An older one must not hold the issue for ever.
    newest = records[0].merged_at if records else None
    undecided |= {pull for pull, merged_at in unlinked.items() if newest is None or merged_at >= newest}
    return PullFacts(tuple(records), *map(frozenset, (candidates, unlinked, undecided, closed)))


async def pull_facts(
    db: AsyncSession, issues: Mapping[IssueKey, Collection[str]], read: Mapping[_PullKey, PullOutcome] | None = None,
) -> dict[IssueKey, PullFacts]:
    """The facts of each issue, from one state of the ledger. Every issue asked for is in the result.

    ``issues`` has all names, in lower case, of the repository of each issue: what is known under one of them counts for
    all. ``read`` has outcomes that are perhaps not stored. As for stored ones, a merge wins over a close.
    """
    current = await _current_pulls(db, {(name, issue[1]) for issue, names in issues.items() for name in names})
    index = await _current_index(db)
    return {issue: _settle(index, (issue[0].lower(), issue[1]), names, current, read or {})
            for issue, names in issues.items()}


async def _own_facts(db: AsyncSession, issues: Collection[IssueKey]) -> dict[IssueKey, PullFacts]:
    return await pull_facts(db, {issue: {issue[0].lower()} for issue in issues})


async def delivery_records(
    db: AsyncSession, issues: Collection[IssueKey],
) -> dict[IssueKey, tuple[DeliveryRecord, ...]]:
    """The merged pull requests of each issue, the newest first. Every issue asked for is in the result."""
    return {issue: facts.records for issue, facts in (await _own_facts(db, issues)).items()}


async def candidate_pulls(db: AsyncSession, issues: Collection[IssueKey]) -> dict[IssueKey, frozenset[int]]:
    """The factory's pull requests for each issue whose outcome is not known. Every issue asked for is in the result."""
    return {issue: facts.candidates for issue, facts in (await _own_facts(db, issues)).items()}


async def closed_pulls(db: AsyncSession, issues: Collection[IssueKey]) -> dict[IssueKey, frozenset[int]]:
    """The factory's pull requests for each issue that are no candidates only because they were seen closed unmerged.

    That can be out of date. Read them again before a decision depends on them.
    """
    return {issue: facts.closed for issue, facts in (await _own_facts(db, issues)).items()}


async def read_pull_outcome(client: GithubClient, repository: str, number: int, *, token: str | None) -> PullOutcome:
    """Ask GitHub what became of one pull request. Everything that is not a clear answer about it is ``unreadable``."""
    unreadable = PullOutcome("unreadable", None, None)
    owner, name = repository.split("/")
    try:
        pull = await client.get_pull(owner, name, number, token=token)
    except (GithubClientResponseError, httpx.HTTPError):
        return unreadable
    base = pull.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    if (type(pull.get("number")) is not int or pull["number"] != number
            or not isinstance(full_name, str) or full_name.lower() != repository.lower()):
        return unreadable
    state, merged = pull.get("state"), pull.get("merged")
    if state == "closed" and merged is True:
        # A merge without its commit or time is asked again: only the first one is stored, so it must be complete.
        outcome = PullOutcome("merged", pull.get("merge_commit_sha"), audit._parse_time(pull.get("merged_at")))
        return outcome if _is_complete(outcome) else unreadable
    if state in ("open", "closed") and merged is False and pull.get("merged_at", "missing") is None:
        # The commit that such an answer can name is a test merge.
        return PullOutcome("open" if state == "open" else "closed_unmerged", None, None)
    return unreadable


def _is_complete(outcome: PullOutcome) -> bool:
    return outcome.state == "closed_unmerged" or (
        outcome.state == "merged" and audit.commit_sha(outcome.merge_commit_sha) is not None
        and outcome.merged_at is not None)


async def store_pull_outcome(
    db: AsyncSession, repository: str, issue_number: int, number: int, outcome: PullOutcome,
) -> None:
    """Record a merge or a close in the caller's transaction, each once for a pull request. Others are not stored.

    The same outcome again is a repeat. A second merge that differs raises ``ReplayConflictError``: the caller must
    treat the pull request as unresolved. If two transactions store the same outcome for the first time together, one
    of them fails, and its caller must roll back.
    """
    if not _is_complete(outcome):
        return
    owner, name = repository.lower().split("/")
    artifact = f"{owner}/{name}/pull/{number}"
    await audit.record_event(
        db, event_kind=OUTCOME_KIND, source="delivery_records.store_pull_outcome", occurred_at=datetime.utcnow(),
        actor=audit.derive_actor(actor_kind="scheduler", scheduler="github_watcher"), fact_time=outcome.merged_at,
        operation_id=f"{OUTCOME_KIND}:{artifact}/{outcome.state}",
        # The ledger compares these values with the first event's, but not the commit in the snapshot.
        after_values={"outcome": outcome.state, "merge_commit_sha": outcome.merge_commit_sha},
        context_snapshot={"repo_owner": owner, "repo_name": name, "issue_number": issue_number, "pr_number": number,
                          "artifact": artifact, "merge_commit_sha": outcome.merge_commit_sha})
