"""Which names are one repository (#2688).

The factory's records have only the name that a repository had then. GitHub's number for it never changes, so names
with the same number are one repository. A name that had two numbers belongs to nobody: records under it can be those
of either repository, so they never prove anything. They can only make a dependency wait.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from sqlalchemy import String, cast, delete, false, func, inspect, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    GithubIssueClosure, GithubMilestoneWait, GithubRepositoryName, GithubWorkItem, TeamGithubScope,
)
from app.services.delivery_records import recorded_issues
from app.services.github_client import GithubClient, GithubClientResponseError, is_repository_name
from app.services.github_rate_limit_service import GithubRateLimited
from app.services.operations_health_service import operations_health_service

_RECHECK = timedelta(hours=1)


@dataclass(frozen=True)
class Aliases:
    names: frozenset[str]  # all of this one repository; its records are under each of them
    unresolved: frozenset[str]  # nobody can say whose they are; also the name itself while it has no number


async def known_names(db: AsyncSession) -> dict:
    """What GitHub said about each name."""
    # A v4.6.1 database does not have the table. A failed query would end the caller's transaction on PostgreSQL.
    known = (await db.execute(select(
        GithubRepositoryName.name, GithubRepositoryName.repository_id, GithubRepositoryName.conflict,
        GithubRepositoryName.checked_at))).all() if await db.run_sync(
            lambda session: inspect(session.connection()).has_table(GithubRepositoryName.__tablename__)) else ()
    return {row.name: row for row in known}


async def _names(db: AsyncSession) -> tuple[set[str], set[str], dict]:
    """The names of current scopes, the names in delivery events, and what GitHub said about each name."""
    scopes = await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name))
    return ({f"{owner}/{name}".lower() for owner, name in scopes},
            {repository for repository, _ in await recorded_issues(db)}, await known_names(db))


async def checked_number(db: AsyncSession, repository: str) -> int | None:
    """The number that GitHub gave for this name within the last hour. ``None``: ask, the name can have moved."""
    row = (await known_names(db)).get(repository.lower())
    if row is None or row.conflict or row.checked_at <= datetime.utcnow() - _RECHECK:
        return None
    return row.repository_id


async def aliases(db: AsyncSession, repository: str, repository_id: int | None) -> Aliases:
    """The names of a repository that GitHub calls ``repository`` now. ``repository_id``: its number, when known."""
    name = repository.lower()
    scopes, recorded, known = await _names(db)
    numbers = {each: row.repository_id for each, row in known.items()
               if row.repository_id is not None and not row.conflict}
    number = repository_id if repository_id is not None else numbers.get(name)
    names = {each for each, own in numbers.items() if own == number}
    unresolved = (scopes | recorded | known.keys()) - numbers.keys()
    if name in known and known[name].conflict or numbers.get(name, number) != number:
        unresolved.add(name)  # the records under it can be those of another repository
    else:
        names.add(name)
    return Aliases(frozenset(names), frozenset(unresolved))


async def current_names(db: AsyncSession, watched: Collection[str]) -> dict[str, str]:
    """The other names of the watched repositories, each with the name that is watched. All names are in lower case.

    Only GitHub's number joins two names. A watched name stands for itself. If two watched names have one number,
    nobody can say to which of them an earlier name belongs, so it is not in the result.
    """
    numbers = {name: row.repository_id for name, row in (await known_names(db)).items()
               if row.repository_id is not None and not row.conflict}
    holders = defaultdict(list)
    for name in set(watched) & numbers.keys():
        holders[numbers[name]].append(name)
    return {name: holders[number][0] for name, number in numbers.items()
            if name not in watched and len(holders[number]) == 1}


async def has_unresolved_record(db: AsyncSession, found: Aliases, issue_number: int) -> bool:
    """Whether the factory has a record of an issue with this number that perhaps belongs to the repository."""
    names = found.unresolved - found.names
    if any(number == issue_number and repository in names for repository, number in await recorded_issues(db)):
        return True
    rows = await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name).join(
        GithubWorkItem, GithubWorkItem.scope_id == TeamGithubScope.id).where(
        GithubWorkItem.issue_number == issue_number))
    return any(f"{owner}/{name}".lower() in names for owner, name in rows)


async def confirmed_number(db: AsyncSession, client: GithubClient, old: str, new: str) -> int | None:
    """The number of a repository that GitHub now calls ``new``, when it is the one that is known as ``old``.

    ``None``: not confirmed, so the names must count as two repositories. Without a number of ``old`` GitHub is not
    asked. ``db`` must have no pending writes: this ends the transaction.
    """
    known = (await known_names(db)).get(old.lower())
    await db.rollback()  # no request runs in a transaction
    if known is None or known.conflict or known.repository_id is None or not is_repository_name(new):
        return None
    try:
        answer = await client.resolve_repository(*new.split("/"))
    except (GithubRateLimited, GithubClientResponseError, httpx.HTTPError):
        return None
    # A redirect from ``new`` means that it is an old name too. The next poll could not read it.
    return known.repository_id if answer and (answer[0], answer[1].lower()) == (
        known.repository_id, new.lower()) else None


async def take_new_name(db: AsyncSession, scope_id: int, old: str, new: str, number: int) -> bool:
    """Give the live records of a scope the new name of its repository, in the transaction of the caller.

    ``number``: from ``confirmed_number``. The caller has the writer lock, so what is known is read again. False:
    nothing has changed. Holds need no change, because they belong to the scope and the item. Finished records keep
    the name of their time, and the number joins them.
    """
    known = await known_names(db)
    before, after = known.get(old.lower()), known.get(new.lower())
    if before is None or before.conflict or before.repository_id != number or after is not None and (
            after.conflict or after.repository_id not in (None, number)):
        return False
    await _learn(db, new.lower(), number, datetime.utcnow())
    owner, name = new.split("/")
    # An open closure is found by the exact name. Under the old one the issue would stay open for ever.
    await db.execute(update(GithubIssueClosure).where(
        GithubIssueClosure.work_item_id.in_(select(GithubWorkItem.id).where(GithubWorkItem.scope_id == scope_id)),
        GithubIssueClosure.completed_at.is_(None),
        func.lower(GithubIssueClosure.repo_owner + "/" + GithubIssueClosure.repo_name) == old.lower(),
    ).values(repo_owner=owner, repo_name=name).execution_options(synchronize_session=False))
    # A wait without this repository can be of an earlier one (#1337).
    same = func.lower(func.coalesce(GithubMilestoneWait.repository, "")) == old.lower()
    await db.execute(delete(GithubMilestoneWait).where(
        GithubMilestoneWait.scope_id == scope_id, ~same).execution_options(synchronize_session=False))
    await db.execute(update(GithubMilestoneWait).where(
        GithubMilestoneWait.scope_id == scope_id, same,
    ).values(repository=new).execution_options(synchronize_session=False))
    # No poll renews the address of an item. A later item of the same issue is found by it.
    issue = cast(GithubWorkItem.issue_number, String)
    await db.execute(update(GithubWorkItem).where(
        GithubWorkItem.scope_id == scope_id,
        func.lower(GithubWorkItem.issue_url) == literal(f"https://github.com/{old}/issues/".lower()) + issue,
    ).values(issue_url=literal(f"https://github.com/{new}/issues/") + issue).execution_options(
        synchronize_session=False))
    return True


async def refresh_names(db: AsyncSession, client: GithubClient, *, limit: int = 5, first: str | None = None) -> None:
    """Ask GitHub about at most ``limit`` names. ``db`` must have no pending writes: this commits.

    Without a number a name is asked again after an hour, and so is the name of a current scope. ``first``: a name to
    ask now, however short ago it was checked.
    """
    now = datetime.utcnow()
    scopes, recorded, known = await _names(db)
    await db.commit()  # no request runs in a transaction
    before = {name for name, row in known.items() if row.conflict}
    due = sorted((scopes | recorded) - known.keys(), key=lambda name: (name not in scopes, name))
    old = sorted((row for row in known.values() if row.checked_at <= now - _RECHECK), key=lambda row: row.checked_at)
    due += [row.name for row in old if row.repository_id is None]
    due += [row.name for row in old if row.repository_id is not None and row.name in scopes]
    if first is not None:
        due = [first.lower(), *(name for name in due if name != first.lower())]
    current: dict[str, str | None] = {}
    for name in [name for name in due if is_repository_name(name)][:limit]:
        try:
            answer = await client.resolve_repository(*name.split("/"))
        except (GithubRateLimited, httpx.TransportError):
            break  # this says nothing about the name
        except (GithubClientResponseError, httpx.HTTPStatusError):
            answer = None  # not stored as a fault: the name only stays without a number, or keeps the one it has
        number = answer[0] if answer else None
        await _learn(db, name, number, now)
        if answer:
            current[name] = answer[1]
            if answer[1].lower() != name:
                await _learn(db, answer[1].lower(), number, now)
        await db.commit()
    after = set((await db.scalars(select(GithubRepositoryName.name).where(GithubRepositoryName.conflict))).all())
    await db.commit()
    # A conflict is reported when it is found. Later the name says nothing about the scope that watches it, so then
    # only a report that is missing is made (#2984).
    for name in after & before:
        if (current.get(name) or name).lower() == name:
            current.pop(name, None)
    await operations_health_service.record_repository_names(current | dict.fromkeys(after - before), after)


async def _learn(db: AsyncSession, name: str, number: int | None, now: datetime) -> None:
    """Store an answer in one statement. The first number stays, and another one is a conflict for ever."""
    table = GithubRepositoryName
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(table).values(name=name, repository_id=number, conflict=False, checked_at=now)
    new = statement.excluded
    await db.execute(statement.on_conflict_do_update(index_elements=["name"], set_={
        "repository_id": func.coalesce(table.repository_id, new.repository_id),
        "conflict": or_(table.conflict, func.coalesce(table.repository_id != new.repository_id, false())),
        "checked_at": new.checked_at,
    }))
