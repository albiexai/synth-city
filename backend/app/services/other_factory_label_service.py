"""The ready labels of other factories (#3543, #2901, design in #3219).

Labels decide which factory an issue belongs to. With both, neither side can know it. An issue that has not begun waits
until a person removes one of the labels. Work that has begun goes on, and the Leader hears of it once. A campaign does
not count an issue that only another factory has.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from hashlib import sha256

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import GithubWorkItem, MailMessage, TeamGithubScope
from app.services.ready_list_service import ReadyList
from app.services.session_recovery import recover_session

logger = logging.getLogger(__name__)

OTHER_FACTORY_LABEL = "other_factory_label"
OTHER_FACTORY_NOTE = "This issue also has the ready label of another factory. Remove one of the two."


def other_ready_labels(scope: TeamGithubScope) -> frozenset[str]:
    """For comparisons: GitHub does not distinguish upper and lower case in the name of a label."""
    return frozenset(label.casefold() for label in scope.other_ready_labels or ())


def has_other_ready_label(scope: TeamGithubScope, labels: Iterable[str]) -> bool:
    return not other_ready_labels(scope).isdisjoint(label.casefold() for label in labels)


def of_another_factory(scopes: Iterable[TeamGithubScope], labels: Iterable[str]) -> bool:
    """Whether the labels give an issue to another factory (#2901). ``scopes`` are the team's scopes of its repository.

    Any doubt means own: no label, a label that could not be read, or one of the own ready and design labels.
    """
    scopes, names = list(scopes), {label.casefold() for label in labels}
    own = {label.casefold() for scope in scopes for label in (scope.dispatch_label, scope.design_label)}
    return names.isdisjoint(own) and any(has_other_ready_label(scope, names) for scope in scopes)


async def issues_elsewhere(
    db: AsyncSession, preset_id: int, labels: Mapping[tuple[str, int], Iterable[str]],
) -> frozenset[tuple[str, int]]:
    """The issues of a team's campaign that another factory has (#2901): by their labels, and never worked on here.

    ``labels`` is by (repository in lower case, issue number). A delivery stays here too: the caller knows them.
    """
    scopes = await _team_scopes(db, preset_id)
    theirs = {key for key, names in labels.items() if of_another_factory(scopes.get(key[0], ()), names)}
    if not theirs:
        return frozenset()
    return frozenset(theirs - await _worked_on(db, set(scopes), {number for _, number in theirs}))


async def work_evidence(db: AsyncSession, preset_id: int) -> tuple[tuple[str, int], ...]:
    """For the cache key of a campaign: the work, of any team, that the rule above can read (#2901)."""
    repositories = {repo for repo, scopes in (await _team_scopes(db, preset_id)).items()
                    if any(map(other_ready_labels, scopes))}
    return tuple(sorted(await _worked_on(db, repositories))) if repositories else ()


async def _team_scopes(db: AsyncSession, preset_id: int) -> dict[str, list]:
    """The team's scopes, by repository in lower case."""
    scopes: dict[str, list] = {}
    for scope in await db.execute(select(
            TeamGithubScope.repo_owner, TeamGithubScope.repo_name, TeamGithubScope.dispatch_label,
            TeamGithubScope.design_label, TeamGithubScope.other_ready_labels,
    ).where(TeamGithubScope.preset_id == preset_id)):
        scopes.setdefault(f"{scope.repo_owner}/{scope.repo_name}".lower(), []).append(scope)
    return scopes


async def _worked_on(db: AsyncSession, repositories: set[str], numbers: set[int] | None = None) -> set[tuple[str, int]]:
    """The issues of these repositories that any team of this factory has worked on, under their names now.

    Only a row that was never briefed, without a PR, shows no work.
    """
    from app.services.repository_identity import current_names  # it imports modules that import this one

    names = await current_names(db, repositories)
    query = select(
        TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
    ).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id).where(or_(
        GithubWorkItem.first_brief_at.is_not(None), GithubWorkItem.pr_number.is_not(None),
        GithubWorkItem.dispatch_status.not_in(("pending", "cancelled"))))
    if numbers is not None:
        query = query.where(GithubWorkItem.issue_number.in_(numbers))
    worked = set()
    for owner, name, number in await db.execute(query):
        repository = f"{owner}/{name}".lower()
        repository = names.get(repository, repository)
        if repository in repositories:
            worked.add((repository, number))
    return worked


async def tell_leader_of_begun_work(db: AsyncSession, scope: TeamGithubScope, ready: ReadyList) -> None:
    """One message for each work item, for ever. Without an enabled Leader, the next poll tries again.

    It uses the labels that the poll has read. ``db`` must have no pending writes: this commits. A failure is logged.
    """
    from app.services.agent_mail_service import agent_mail_service
    from app.services.github_terminal_revision_service import TERMINAL_ITEMS

    numbers = [number for number, issue in ready.listed.items()
               if has_other_ready_label(scope, (label["name"] for label in issue["labels"]))]
    if not numbers:
        return
    scope_id = scope.id
    try:
        begun = (await db.scalars(select(GithubWorkItem).where(
            GithubWorkItem.scope_id == scope_id, GithubWorkItem.issue_number.in_(numbers),
            GithubWorkItem.first_brief_at.is_not(None), GithubWorkItem.milestone_replaced_at.is_(None),
            GithubWorkItem.dispatch_status.not_in(TERMINAL_ITEMS)).order_by(GithubWorkItem.id))).all()
        for item in begun:
            # SQLite can give the id of a deleted row to a new one.
            key = "other-factory-label:" + sha256(f"{item.id}:{item.created_at.isoformat()}".encode()).hexdigest()
            _, leader = await agent_mail_service._dispatch_participants(db, item)
            if leader is None or await db.scalar(select(MailMessage.id).where(MailMessage.delivery_key == key)):
                continue
            await agent_mail_service.send_direct_message(
                db, recipient_member_id=leader.id, delivery_key=key,
                subject=f"Issue #{item.issue_number} also has the ready label of another factory",
                body_markdown=(
                    f"The work on issue #{item.issue_number} has begun here and goes on. Another factory can start the "
                    "same issue. Decide which factory keeps it, and remove the label of the other one. To give it away, "
                    "end the work here first."))
        await db.commit()
    except Exception as error:  # noqa: BLE001 - a message never stops the poll, and the next one tries again
        logger.warning("The Leader of scope %s could not be told: %s", scope_id, type(error).__name__)
        await recover_session(db, error, discard=True)
        await db.refresh(scope)
