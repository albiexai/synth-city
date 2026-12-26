"""Say what an item waits for, in the words that one reader may see.

Every page, API answer and message gets its text here. An ``Evaluation`` names issues of any repository that the
factory's GitHub access can read, so it never leaves the services as it is.
"""
from __future__ import annotations

from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import MailAgentSession, TeamGithubScope
from app.models.factory_schemas import CycleInfo, CycleIssue, DependencyBlocker, DependencyInfo
from app.services.campaign_progress_service import IssueKey
from app.services.dependency_rules import BaseTarget, BlockerResult, Evaluation, HoldReason, Unproven, _same_repository
from app.services.issue_links_service import Blocker
from app.services.repository_identity import known_names
from app.services.supervisor_ownership import teams_acting

if TYPE_CHECKING:
    from app.api.v1.read_authority import ReadIdentity
    from app.services.dependency_display_service import Cycle

HIDDEN_TEXT = "Waiting for an issue in another repository"
# Not "blocked", which ends by itself, and not "links_unread", which is a health finding.
ATTENTION_REASONS: frozenset[HoldReason] = frozenset({
    "blocker_unknown", "repository_unresolved", "blocker_cancelled", "blocker_reopened", "merge_unproven",
    "merge_not_in_base",
})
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
    # GitHub's number for each name that the factory knows. None: the name had two, so another repository has it now.
    numbers: Mapping[str, int | None] = field(default_factory=dict)

    @property
    def key(self) -> Hashable:
        """All that decides what this reader sees. An answer for one key is never given to a reader with another."""
        return self.repositories, frozenset(self.numbers.items())

    def sees(self, blocker: Blocker, target: BaseTarget) -> bool:
        """The numbers decide first. A name alone can belong to another repository than the one that a scope names."""
        if self.is_own(blocker, target):
            return True
        number = self.numbers.get(blocker.repository)
        return blocker.repository in self.repositories and (
            number is None or blocker.repository_id in (None, number))

    def is_own(self, blocker: Blocker, target: BaseTarget) -> bool:
        name = target.repository.lower()
        if name in self.numbers:
            number = self.numbers[name]
            # The target can be read by its name, so another number is the one of a repository that has the name now.
            if number is None or target.repository_id not in (None, number):
                return False
            target = replace(target, repository_id=number)
        return _same_repository(blocker, target) is True


async def reader_for(db: AsyncSession, principal: ReadIdentity | None) -> Reader:
    """A signed-in person sees all repository scopes, a Supervisor and a Mail member those of their teams.

    A scope name counts only with one verified number: without it nobody knows which repository has the name.
    ``None`` is the reader for text that all readers share: status_note, health findings and logs.
    """
    from app.api.v1.read_authority import ActorReadIdentity
    from app.services.principal import Principal

    numbers = {name: None if row.conflict else row.repository_id for name, row in (await known_names(db)).items()
               if row.conflict or row.repository_id is not None}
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
        return Reader(frozenset(), numbers)
    if teams is not None:
        scopes = scopes.where(TeamGithubScope.preset_id.in_(teams))
    names = {f"{owner}/{name}".lower() for owner, name in await db.execute(scopes)}
    return Reader(frozenset(name for name in names if numbers.get(name) is not None), numbers)


def _url(repository: str, number: int) -> str:
    return f"https://github.com/{repository}/issues/{number}"


def _project_blocker(
    result: BlockerResult, evaluation: Evaluation, reader: Reader, *, held: bool,
) -> DependencyBlocker:
    blocker, target = result.blocker, evaluation.target
    if not reader.sees(blocker, target):
        return DependencyBlocker(reason=result.reason, text=HIDDEN_TEXT, hidden=True)
    # The other reasons can also come after the start, so they keep their text in a warning.
    text = "Started before {issue} was linked" if result.reason == "blocked" and not held else _TEXTS[result.reason]
    if result.link_unverified:
        text = _UNLINKED_TEXT
    elif result.unproven:
        text += _DETAILS[result.unproven]
    name = f"#{blocker.number}" if reader.is_own(blocker, target) else f"{blocker.repository}#{blocker.number}"
    return DependencyBlocker(
        repository=blocker.repository, number=blocker.number, title=blocker.title,
        url=_url(blocker.repository, blocker.number), reason=result.reason,
        text=text.format(issue=name, branch=target.branch), hidden=False,
    )


def project_blocker(blocker: Blocker, reason: HoldReason, target: BaseTarget, reader: Reader) -> DependencyBlocker:
    """One blocker outside an item's own answer, such as a station of the chain view, by the same rules."""
    text = _TEXTS[reason]
    if not reader.sees(blocker, target):
        return DependencyBlocker(reason=reason, text=HIDDEN_TEXT, hidden=True)
    name = f"#{blocker.number}" if reader.is_own(blocker, target) else f"{blocker.repository}#{blocker.number}"
    return DependencyBlocker(
        repository=blocker.repository, number=blocker.number, title=blocker.title,
        url=_url(blocker.repository, blocker.number), reason=reason,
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


def needs_attention(info: DependencyInfo | None) -> bool:
    """Whether someone must act on what an item waits for. The filter of the work list uses it; #2707 adds its cases here.

    It reads the answer for one reader, so a list or a count that it makes says nothing that this answer does not say.
    A started item only has its warning, except in a cycle: that holds the others.
    """
    if info is None:
        return False
    if info.cycle is not None:
        return True
    return info.state == "held" and not ATTENTION_REASONS.isdisjoint(
        {info.reason, *(blocker.reason for blocker in info.blockers)})


def project_cycle(cycle: Cycle, reader: Reader, target: BaseTarget) -> CycleInfo:
    """Name the visible issues of a cycle, for an item of ``target``. It says that others exist, but not how many.

    The rules are those of ``project``. An issue with two repository numbers is hidden: nobody knows which one is meant.
    """
    issues, names = [], []
    for links in cycle.links:
        numbers = {link.repository_id for link in links} - {None}
        if len(numbers) > 1 or not all(reader.sees(link, target) for link in links):
            continue
        link = min(links, key=lambda link: link.repository)
        issues.append(CycleIssue(
            repository=link.repository, number=link.number, url=_url(link.repository, link.number)))
        names.append(f"#{link.number}" if reader.is_own(link, target) else f"{link.repository}#{link.number}")
    hidden = len(issues) < len(cycle.links)
    if hidden:
        names.append("an issue in another repository")
    if not issues:
        text = HIDDEN_TEXT
    elif len(names) == 1:
        text = f"{names[0]} waits for itself"
    else:
        text = f"{', '.join(names[:-1])} and {names[-1]} wait for each other"
    return CycleInfo(text=text, hidden=hidden, issues=issues)
