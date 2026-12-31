"""The merged pull requests that delivered an issue which this factory did not deliver (#3220).

A merged pull request of the repository counts when GitHub names it as the one that closed the issue, or when it refers
to the issue and its description has a closing word of GitHub directly before the number. GitHub ignores those words
outside the default branch, so its own data has no closing pull request for a release branch. Words in code, quotes and
HTML comments do not count. Only a clear answer that was read to its end says "no pull request".
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

import httpx

from app.services.factory_audit_service import commit_sha
from app.services.github_client import GithubClientResponseError

BATCH = 20  # issues in one request
# A wrong shape raises one of the last four. Every one of them holds the item.
_UNREADABLE = (GithubClientResponseError, httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError)
# One expression, so that what starts first wins: a fence in a comment is comment, and "<!--" in code is code.
_NOT_TEXT = re.compile(r"""
      <!--.*?(?:-->|\Z)                                                     # a comment
    | ^[ ]{0,3}(?P<fence>`{3,}(?=[^`\n]*$)|~{3,})[^\n]*                     # fenced code, also without its end
      .*?(?:^[ ]{0,3}(?P=fence)[`~]*[ \t]*$|\Z)
    | ^[ ]{0,3}>[^\n]*(?:\n(?![ \t]*$)[^\n]*)*                              # a quote and the lines that continue it
    | (?:\A|(?<=\n\n))(?:(?:[ ]{4}|\t)[^\n]*(?:\n|\Z))+                     # indented code
    | (?<!`)(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=ticks)(?!`)    # code in a line
    | <(?P<tag>pre|code|blockquote)\b.*?(?:</(?P=tag)>|\Z)
""", re.MULTILINE | re.DOTALL | re.VERBOSE | re.IGNORECASE)


def closes(body: str, repository: str, number: int) -> bool:
    """Whether the description says that the pull request closes this issue of its repository."""
    text = _NOT_TEXT.sub("\0", body.replace("\r\n", "\n"))  # not a space: that would join a word and a number
    word = r"(?<![\w-])(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?):?[ \t]+"
    return re.search(rf"{word}(?:{re.escape(repository)})?#{number}(?!\w)", text, re.IGNORECASE) is not None


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("A time without its zone")
    return parsed


def _has_more(issue: object) -> bool:
    try:
        return issue["timelineItems"]["pageInfo"]["hasNextPage"] is True
    except (KeyError, TypeError):
        return False


async def _merges(github, owner: str, name: str, answer: dict, number: int, token: str | None) -> tuple[str, ...]:
    """The merge commits of one issue, the newest first. ``answer`` has its first page."""
    pages = [answer[f"i{number}"]]
    while (info := pages[-1]["timelineItems"]["pageInfo"])["hasNextPage"] is not False:
        if info["hasNextPage"] is not True or not info["endCursor"]:
            raise GithubClientResponseError("GitHub issue timeline pagination was invalid")
        page = await github.read_closing(owner, name, [number], cursor=info["endCursor"], token=token)
        pages.append(page[f"i{number}"])
    closing = pages[0]["closedByPullRequestsReferences"]
    if closing["pageInfo"]["hasNextPage"] is not False or any(page["number"] != number for page in pages):
        raise GithubClientResponseError("GitHub closing references were incomplete")
    named, referring, reopened = [*closing["nodes"]], [], None
    for event in (event for page in pages for event in page["timelineItems"]["nodes"]):
        if event["__typename"] == "ReopenedEvent":
            at = _time(event["createdAt"])
            reopened = max(reopened or at, at)
        elif event["__typename"] == "ClosedEvent":
            if event["closer"] is not None:  # None: closed by hand
                named.append(event["closer"])
        else:
            referring.append(event["source"])
    merges: dict[str, datetime] = {}
    for pull, by_github in [*((each, True) for each in named), *((each, False) for each in referring)]:
        if pull["__typename"] != "PullRequest":
            continue
        if type(answer["databaseId"]) is not int:
            raise GithubClientResponseError("GitHub gave no number of the repository")
        if pull["repository"]["databaseId"] != answer["databaseId"] or pull["merged"] is False:
            continue
        merged_at = _time(pull["mergedAt"])
        if reopened and merged_at < reopened:  # GitHub gives whole seconds: in the same second it still counts
            continue
        if by_github or closes(pull["body"], answer["nameWithOwner"], number):
            sha = commit_sha(pull["mergeCommit"]["oid"])
            if sha is None or pull["merged"] is not True:
                raise GithubClientResponseError("GitHub merge evidence was incomplete")
            merges[sha] = merged_at
    return tuple(sorted(merges, key=merges.__getitem__, reverse=True))


async def read_closing(
    github, repository: str, repository_id: int | None, numbers: Sequence[int],
    results: dict[int, tuple[str, ...] | None], *, token: str | None,
) -> None:
    """Put into ``results`` the merge commits of each issue, or ``None`` when it could not be read.

    ``github`` counts its requests. An issue that they did not reach stays out, and the end of the room passes through.
    """
    owner, name = repository.split("/")
    try:
        answer = await github.read_closing(owner, name, numbers, token=token)
        if repository_id not in (None, answer["databaseId"]):
            raise GithubClientResponseError("GitHub answered for another repository")
    except _UNREADABLE:
        if len(numbers) == 1 or github.room.ended:
            results.update(dict.fromkeys(numbers))
            return
        for number in numbers:  # one issue that cannot be read must not hold the others
            await read_closing(github, repository, repository_id, [number], results, token=token)
        return
    # Those with one page first: a further page can use up the room.
    for number in sorted(numbers, key=lambda each: _has_more(answer.get(f"i{each}"))):
        try:
            results[number] = await _merges(github, owner, name, answer, number, token)
        except _UNREADABLE:
            results[number] = None
