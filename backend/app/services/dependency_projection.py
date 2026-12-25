"""Say what an item waits for, in the words that one reader may see.

Every page, API answer and message gets its text here. An ``Evaluation`` names issues of any repository that the
factory's GitHub access can read, so it never leaves the services as it is.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import MailAgentSession, TeamGithubScope
from app.models.factory_schemas import CycleInfo, CycleIssue, DependencyBlocker, DependencyInfo
from app.services.campaign_progress_service import IssueKey
from app.services.dependency_rules import BlockerResult, Evaluation, HoldReason, Unproven, _same_repository
from app.services.supervisor_ownership import teams_acting

if TYPE_CHECKING:
    from app.api.v1.read_authority import ReadIdentity

HIDDEN_TEXT = "Waiting for an issue in another repository"
_TEXTS: dict[HoldReason, str] = {
    "links_unread": "Links not read",
    "blocker_unknown": "Blocked by an issue that cannot be read",
    "repository_unresolved": (
        "The repository of {issue} was renamed or moved, and its records cannot be matched yet"),
    "blocker_cancelled": "{issue} was cancelled. Remove or replace the link",
    "blocker_reopened": "{issue} was reopened",
    "merge_unproven": "The merge of {issue} cannot be proven",
    "merge_not_in_base": "{issue} is merged, but not in {branch}",
    "blocked": "Waiting for {issue}",
}
_UNLINKED_TEXT = "The merge of {issue} cannot be proven: no verified link between the issue and its pull request"
_DETAILS: dict[Unproven, str] = {
    "unreadable": ": the factory could not read it on GitHub",
    "too_many_requests": ": the check needs more requests than one round allows",
}


@dataclass(frozen=True)
class Reader:
    """The repositories, "owner/name" in lower case, whose issues this reader may see. No value means "all".

    Beside them everyone may see the repository of the item itself.
    """
    repositories: frozenset[str]


# For text that all readers share: status_note, health findings and logs. Also for an unknown reader.
SHARED_READER = Reader(frozenset())


async def reader_for(db: AsyncSession, principal: ReadIdentity | None) -> Reader:
    """A signed-in person sees all repository scopes, a Supervisor and a Mail member those of their teams."""
    from app.api.v1.read_authority import ActorReadIdentity
    from app.services.principal import Principal

    scopes = select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
    if isinstance(principal, Principal) and principal.credential == "supervisor_pane":
        teams = await teams_acting(db, principal.supervisor_actor_id) or set()
    elif isinstance(principal, ActorReadIdentity):
        teams = principal.team_ids
    elif isinstance(principal, MailAgentSession):
        teams = {principal.team_preset_id}
    elif isinstance(principal, Principal) or principal == "emergency_key":
        teams = None
    else:
        return SHARED_READER
    if teams is not None:
        scopes = scopes.where(TeamGithubScope.preset_id.in_(teams))
    return Reader(frozenset(f"{owner}/{name}".lower() for owner, name in await db.execute(scopes)))


def _url(repository: str, number: int) -> str:
    return f"https://github.com/{repository}/issues/{number}"


def _project_blocker(
    result: BlockerResult, evaluation: Evaluation, reader: Reader, *, held: bool,
) -> DependencyBlocker:
    blocker, target = result.blocker, evaluation.target
    own = _same_repository(blocker, target) is True
    if not own and blocker.repository not in reader.repositories:
        return DependencyBlocker(reason=result.reason, text=HIDDEN_TEXT, hidden=True)
    # The other reasons can also come after the start, so they keep their text in a warning.
    text = "Started before {issue} was linked" if result.reason == "blocked" and not held else _TEXTS[result.reason]
    if result.link_unverified:
        text = _UNLINKED_TEXT
    elif result.unproven:
        text += _DETAILS[result.unproven]
    name = f"#{blocker.number}" if own else f"{blocker.repository}#{blocker.number}"
    return DependencyBlocker(
        repository=blocker.repository, number=blocker.number, title=blocker.title,
        url=_url(blocker.repository, blocker.number), reason=result.reason,
        text=text.format(issue=name, branch=target.branch), hidden=False,
    )


def project(evaluation: Evaluation, reader: Reader, *, held: bool) -> DependencyInfo | None:
    """What holds the item, or for ``held=False`` the warning of a started one. ``None``: nothing to say."""
    hold = evaluation.hold if held else evaluation.warning
    if hold is None:
        return None
    # An issue can be a link and the mark at once, from two readings. As for the item, the first reason counts.
    order = get_args(HoldReason).index
    results: dict[IssueKey, BlockerResult] = {}
    for result in hold.blockers:
        key = (result.blocker.repository, result.blocker.number)
        if key not in results or order(result.reason) < order(results[key].reason):
            results[key] = result
    blockers = [_project_blocker(result, evaluation, reader, held=held) for result in results.values()]
    # The issue that the text names: one with the reason of the item, and a visible one if there is any.
    named = min((blocker for blocker in blockers if blocker.reason == hold.reason),
                key=lambda blocker: blocker.hidden, default=None)
    return DependencyInfo(
        state="held" if held else "warning", reason=hold.reason,
        text=named.text if named else _TEXTS[hold.reason], blockers=blockers, read_at=evaluation.links.read_at,
    )


def project_cycle(cycle: Sequence[IssueKey], reader: Reader) -> CycleInfo:
    """Name the visible issues of a cycle. It says that others exist, but not how many."""
    visible = [(repository, number) for repository, number in cycle if repository in reader.repositories]
    hidden = len(visible) < len(cycle)
    one_repository = len({repository for repository, _ in visible}) == 1
    names = [f"#{number}" if one_repository else f"{repository}#{number}" for repository, number in visible]
    if hidden:
        names.append("an issue in another repository")
    if not visible:
        text = HIDDEN_TEXT
    elif len(names) == 1:
        text = f"{names[0]} waits for itself"
    else:
        text = f"{', '.join(names[:-1])} and {names[-1]} wait for each other"
    return CycleInfo(
        text=text, hidden=hidden,
        issues=[CycleIssue(repository=repository, number=number, url=_url(repository, number))
                for repository, number in visible],
    )
