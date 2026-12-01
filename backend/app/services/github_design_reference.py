"""Resolve design references from GitHub issue metadata before admission writes."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

import httpx

from app.models.schemas import GithubDesignReviewSettings
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_rate_limit_service import GithubRateLimited

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TRACKER = re.compile(
    r"^ {0,3}(?:\*\*)?(?:parent|tracking issue)(?::\*\*|\*\*:|:)\s+(\S.*)", re.IGNORECASE,
)
_MARKDOWN_LINK = re.compile(r"!?\[[^\]\n]+\]\(([^\s]+)\)")


def _markdown_lines(body: str) -> Iterator[tuple[str, bool]]:
    fence = ""
    for line in body.splitlines():
        match = _FENCE.match(line)
        if fence:
            yield line, False
            if (match and match[1][0] == fence[0] and len(match[1]) >= len(fence)
                    and not match[2].strip()):
                fence = ""
        elif match:
            fence = match[1]
            yield line, False
        else:
            yield line, True


def _design_section(body: str, heading: str) -> str:
    level = None
    content = []
    for line, outside_fence in _markdown_lines(body):
        match = _HEADING.match(line) if outside_fence else None
        if match:
            if level is not None and len(match[1]) <= level:
                break
            title = re.sub(r"[ \t]+#+$", "", match[2]).strip()
            if level is None and title.casefold() == heading.casefold():
                level = len(match[1])
                continue
        if level is not None:
            content.append(line)
    return "\n".join(content).strip()


def _reference_url(content: str) -> str | None:
    match = _MARKDOWN_LINK.fullmatch(content)
    candidate = match[1] if match else content.removeprefix("<").removesuffix(">")
    if any(char.isspace() for char in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not (parsed.username or parsed.password):
            return candidate
    except ValueError:
        pass
    return None


def _issue_reference(issue: dict, settings: GithubDesignReviewSettings, *, inherited: bool) -> dict | None:
    body = issue.get("body")
    section = _design_section(body, settings.reference_heading) if isinstance(body, str) else ""
    if section:
        url = _reference_url(section)
        kind, value, rule = ("url", url, "heading") if url else ("text", section, "heading")
    elif settings.reference_label and any(
        isinstance(label, dict) and isinstance(label.get("name"), str)
        and label["name"].casefold() == settings.reference_label.casefold()
        for label in (issue.get("labels") or [])
    ):
        kind, value, rule = "url", issue["html_url"], "label"
    else:
        return None

    # Inherited items share the same source issue number for later grouping.
    return {
        "kind": kind, "value": value, "rule": rule, "inherited": inherited,
        "source_issue_number": issue["number"], "source_issue_url": issue["html_url"],
    }


def _tracker_number(issue: dict, owner: str, repo: str) -> int | None:
    body = issue.get("body")
    if not isinstance(body, str):
        return None
    issue_prefix = f"https://github.com/{owner}/{repo}/issues/".lower()
    for line, outside_fence in _markdown_lines(body):
        match = _TRACKER.match(line) if outside_fence else None
        if not match:
            continue
        value = match[1]
        link = _MARKDOWN_LINK.match(value)
        reference = (link[1] if link else value.split()[0]).removeprefix("<").rstrip(">.,")
        if reference.startswith("#"):
            digits = reference[1:]
        elif reference.lower().startswith(issue_prefix):
            digits = reference[len(issue_prefix):]
        else:
            continue
        if re.fullmatch(r"[1-9][0-9]{0,15}", digits):
            number = int(digits)
            if number != issue["number"]:
                return number
    return None


async def observe_design_references(
    client: GithubClient, owner: str, repo: str, issues: dict[int, dict],
    already_observed: set[int], settings: GithubDesignReviewSettings,
) -> dict[int, dict | None]:
    """Return observed references. A missing key marks a lookup to retry."""
    observed: dict[int, dict | None] = {}
    pending: dict[int, tuple[str, int]] = {}
    for number, issue in issues.items():
        if number in already_observed:
            continue
        direct = _issue_reference(issue, settings, inherited=False)
        if direct:
            observed[number] = direct
            continue
        tracker = _tracker_number(issue, owner, repo)
        if tracker is not None and tracker in issues:
            observed[number] = _issue_reference(issues[tracker], settings, inherited=True)
        elif tracker is not None:
            pending[number] = ("tracker", tracker)
        elif issue.get("node_id"):
            pending[number] = ("parent", number)
        else:
            observed[number] = None

    if not pending:
        return observed

    parents: dict[tuple[str, int], dict | None] = {}
    capacity = asyncio.Semaphore(4)

    async def read_parent(key: tuple[str, int]) -> None:
        kind, number = key
        async with capacity:
            try:
                if kind == "tracker":
                    parent = await client.get_issue(owner, repo, number)
                else:
                    parent = await client.get_issue_parent(owner, repo, number)
            except (GithubClientResponseError, GithubRateLimited, httpx.HTTPError):
                return
            parents[key] = parent

    # Optional lookups must not hold the SQLite writer or stall ordinary admission.
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(read_parent(key) for key in dict.fromkeys(pending.values())))
    except TimeoutError:
        pass

    for issue_number, key in pending.items():
        if key in parents:
            parent = parents[key]
            observed[issue_number] = _issue_reference(parent, settings, inherited=True) if parent else None
    return observed
