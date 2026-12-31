"""GitHub REST client for autonomous dispatch.

Mostly read-only, but NOT entirely: `create_pull`, `merge_pull`, and
`mark_pull_ready_for_review` write. `merge_pull` is gated on
`scope.merge_policy == "auto"` by its only caller; the other writes have their
own dispatch-stage gates. Deployments that must not write to GitHub should
enforce that with a read-only token rather than relying on this module.
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
import re
from time import monotonic
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx

from app.config import settings
from app.services.github_check_observation import observe_checks
from app.services.github_offline import github_http_client
from app.services.github_rate_limit_service import github_rate_limit_service

_GITHUB_API = "https://api.github.com"
MAX_BLOCKED_BY_ISSUES = 100
_BLOCKED_BY_FIELDS = (
    "number issueDependenciesSummary { totalBlockedBy } "
    "blockedBy(first: 50) { totalCount pageInfo { hasNextPage } "
    "nodes { number title state stateReason repository { databaseId nameWithOwner } } }"
)
# What closed an issue, and which pull requests name it (#3220). ``$c`` is the page of the events of one issue.
MAX_CLOSING_ISSUES = 20
_CLOSING_FRAGMENTS = (
    "fragment merged on PullRequest "
    "{ __typename number merged mergedAt body mergeCommit { oid } repository { databaseId } } "
    "fragment closing on Issue { number "
    "closedByPullRequestsReferences(first: 100, includeClosedPrs: true) { pageInfo { hasNextPage } "
    "nodes { ...merged } } "
    "timelineItems(first: 100, after: $c, itemTypes: [CROSS_REFERENCED_EVENT, CLOSED_EVENT, REOPENED_EVENT]) { "
    "pageInfo { hasNextPage endCursor } nodes { __typename "
    "... on CrossReferencedEvent { source { __typename ...merged } } "
    "... on ClosedEvent { closer { __typename ...merged } } "
    "... on ReopenedEvent { createdAt } } } }"
)
_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REPOSITORY_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,100}/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}")
_REPOSITORY_BY_NUMBER_RE = re.compile(r"https://api\.github\.com(/repositories/([1-9][0-9]{0,17}))")
_GITHUB_LOGIN_RE = re.compile(r"[a-zA-Z0-9-]{1,39}")
_GIT_ENTRY_MODES = {
    "blob": {"100644", "100755", "120000"},
    "tree": {"040000"},
    "commit": {"160000"},
}


def is_positive_int(value: object) -> bool:
    """Whether this can be a GitHub issue number or database id. A bool is not one."""
    return type(value) is int and value > 0


def is_repository_name(value: object) -> bool:
    """Whether this can be a repository's "owner/name", and so a part of a request path."""
    return isinstance(value, str) and _REPOSITORY_NAME_RE.fullmatch(value) is not None


class GithubClientResponseError(RuntimeError):
    """GitHub returned a response Albiex Synth City cannot safely interpret."""


class GithubGraphqlError(GithubClientResponseError):
    """GitHub answered a GraphQL request with errors other than a rate limit."""

    def __init__(self, errors: object, response: httpx.Response):
        # The errors are GitHub text. They stay out of the message, which callers may log.
        self.errors = errors
        self.response = response
        super().__init__("GitHub GraphQL answer contained errors")


class GithubMergeUnconfirmed(GithubClientResponseError):
    """GitHub answered a merge request with success but did not say ``merged: true``."""

    def __init__(self, merged: object) -> None:
        super().__init__("GitHub merge response did not confirm the merge")
        self.merged = merged


def confirmed_merge(answer: dict) -> dict:
    """The answer to a merge request, only when it confirms the merge."""
    if answer.get("merged") is not True:
        raise GithubMergeUnconfirmed(answer.get("merged"))
    return answer


class GithubCampaignPaginationError(GithubClientResponseError):
    """A campaign page was refused for a reason safe to log."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"GitHub campaign pagination refused: {reason}")


_CAMPAIGN_REPOSITORY_ID_TTL = 300
_CAMPAIGN_REPOSITORY_CACHE_LIMIT = 128


# Explicit bound for shared GitHub list pagination. Exceeding it is an
# incomplete observation, not a complete list.
MAX_LIST_PAGES = 10
MAX_PULL_FILES = 3000
MAX_ATTRIBUTE_BYTES = 64 * 1024


@dataclass(frozen=True)
class GithubCommitSnapshot:
    sha: str
    tree_sha: str


@dataclass(frozen=True)
class GithubTreeEntry:
    path: str
    mode: str
    object_type: str
    sha: str


@dataclass(frozen=True)
class GithubPullFile:
    path: str
    lines: int


@dataclass(frozen=True)
class GithubUserProfile:
    github_user_id: int
    login: str
    name: str | None
    avatar_url: str | None
    created_at: str | None


class GithubClient:
    """Thin async wrapper over the GitHub calls dispatch needs."""

    def __init__(self, http: httpx.AsyncClient | None = None, token: str | None = None):
        self._http = http
        self._token = token if token is not None else settings.github_token
        self._campaign_repository_ids: dict[str, tuple[str, float]] = {}

    def _client(self) -> httpx.AsyncClient:
        client = self._http if self._http is not None else github_http_client(_GITHUB_API, settings)
        github_rate_limit_service.install(client)
        return client

    def require_poll_available(self) -> None:
        github_rate_limit_service.require_available(self._headers().get("Authorization"))

    def _headers(self, token: str | None = None) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json"}
        authorization = self._token if token is None else token
        if authorization:
            headers["Authorization"] = f"Bearer {authorization}"
        return headers

    @staticmethod
    def _git_sha(value: object, label: str) -> str:
        if not isinstance(value, str) or _GIT_SHA_RE.fullmatch(value) is None:
            raise GithubClientResponseError(f"GitHub {label} SHA was invalid")
        return value

    @staticmethod
    def _require_expected_response(
        response: httpx.Response,
        *,
        endpoint: str,
        label: str,
    ) -> None:
        parsed = urlsplit(str(response.request.url))
        if (
            parsed.scheme != "https"
            or parsed.hostname != "api.github.com"
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path != endpoint
        ):
            raise GithubClientResponseError(
                f"Unsafe GitHub {label} response location"
            )

    @staticmethod
    def _git_path(value: object) -> str:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise GithubClientResponseError("GitHub tree entry path was invalid")
        if value.startswith("/") or any(part in {"", ".", ".."} for part in value.split("/")):
            raise GithubClientResponseError("GitHub tree entry path was invalid")
        return value

    @staticmethod
    def _json_object(response: httpx.Response, label: str) -> dict:
        try:
            body = response.json()
        except ValueError as exc:
            raise GithubClientResponseError(
                f"GitHub {label} response was not valid JSON"
            ) from exc
        if not isinstance(body, dict):
            raise GithubClientResponseError(
                f"GitHub {label} response was not an object"
            )
        return body

    @staticmethod
    def _json_list(response: httpx.Response, label: str) -> list:
        try:
            body = response.json()
        except ValueError as exc:
            raise GithubClientResponseError(
                f"GitHub {label} response was not valid JSON"
            ) from exc
        if not isinstance(body, list):
            raise GithubClientResponseError(
                f"GitHub {label} response was not a list"
            )
        return body

    async def get_user_profile(
        self, *, login: str | None = None, access_token: str | None = None,
    ) -> GithubUserProfile | None:
        if login is not None:
            if _GITHUB_LOGIN_RE.fullmatch(login) is None:
                return None
            endpoint = f"/users/{login}"
        elif access_token:
            endpoint = "/user"
        else:
            raise ValueError("A login or an OAuth access token is required")

        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers(access_token))
            if login is not None and response.status_code == 404:
                return None
            github_rate_limit_service.raise_for_status(response)
            data = self._json_object(response, "user profile")
            user_id, returned_login = data.get("id"), data.get("login")
            if (
                type(user_id) is not int or not 0 < user_id < 2**63
                or not isinstance(returned_login, str) or not _GITHUB_LOGIN_RE.fullmatch(returned_login)
            ):
                raise GithubClientResponseError("GitHub returned an invalid user profile")
            fields = (data.get("name"), data.get("avatar_url"), data.get("created_at"))
            if any(value is not None and not isinstance(value, str) for value in fields):
                raise GithubClientResponseError("GitHub returned an invalid user profile")
            return GithubUserProfile(user_id, returned_login, *fields)
        finally:
            if self._http is None:
                await client.aclose()

    async def get_open_issues_by_number(
        self, owner: str, repo: str, numbers: list[int]
    ) -> dict[int, dict]:
        issues = await self.get_issues_by_number(owner, repo, numbers)
        return {
            number: issue
            for number, issue in issues.items()
            if issue.get("state") == "open" and "pull_request" not in issue
        }

    async def get_issues_by_number(
        self, owner: str, repo: str, numbers: list[int]
    ) -> dict[int, dict]:
        if not numbers:
            return {}
        client = self._client()
        result: dict[int, dict] = {}
        try:
            for number in numbers:
                resp = await client.get(
                    f"/repos/{owner}/{repo}/issues/{number}",
                    headers=self._headers(),
                )
                if resp.status_code == 404:
                    continue
                github_rate_limit_service.raise_for_status(resp)
                issue = resp.json()
                if "pull_request" not in issue:
                    result[number] = issue
            return result
        finally:
            if self._http is None:
                await client.aclose()

    async def list_repo_labels(self, owner: str, repo: str) -> list[str]:
        client = self._client()
        endpoint = f"/repos/{owner}/{repo}/labels"
        params = {"per_page": "100"}
        labels: list[str] = []
        seen_urls: set[str] = set()
        next_url: str | None = endpoint
        first = True
        pages_fetched = 0
        try:
            while next_url is not None:
                pages_fetched += 1
                if pages_fetched > MAX_LIST_PAGES:
                    raise GithubClientResponseError("GitHub label pagination bound exceeded")
                if first:
                    response = await client.get(next_url, params=params, headers=self._headers())
                    first = False
                else:
                    response = await client.get(next_url, headers=self._headers())
                github_rate_limit_service.raise_for_status(response)
                current_url = str(response.request.url)
                if current_url in seen_urls:
                    raise GithubClientResponseError("GitHub label pagination cycle detected")
                seen_urls.add(current_url)
                body = self._json_list(response, "repository label list")
                if not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in body):
                    raise GithubClientResponseError("GitHub label list response contained an invalid label")
                labels.extend(label["name"] for label in body)
                next_link = response.links.get("next", {}).get("url")
                if not next_link:
                    next_url = None
                    continue
                candidate = response.request.url.join(next_link)
                parsed = urlsplit(str(candidate))
                query = parse_qs(parsed.query, keep_blank_values=True)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != "api.github.com"
                    or parsed.port is not None
                    or parsed.username is not None
                    or parsed.password is not None
                    or query.get("per_page") != ["100"]
                    or not all(key in {"per_page", "page"} for key in query)
                ):
                    raise GithubClientResponseError("Unsafe GitHub label pagination link")
                if parsed.path != endpoint:
                    # GitHub links later pages by repository id; follow only this repository's id.
                    numeric = re.fullmatch(r"/repositories/([1-9][0-9]*)/labels", parsed.path)
                    repository_endpoint = f"/repos/{owner}/{repo}"
                    if numeric is None or numeric[1] != await self._campaign_repository_id(client, repository_endpoint):
                        raise GithubClientResponseError("Unsafe GitHub label pagination link")
                candidate_text = str(candidate)
                if candidate_text in seen_urls:
                    raise GithubClientResponseError("GitHub label pagination cycle detected")
                next_url = candidate_text
            return labels
        finally:
            if self._http is None:
                await client.aclose()

    async def _campaign_repository_id(
        self, client: httpx.AsyncClient, endpoint: str, *, token: str | None = None,
    ) -> str:
        cached = self._campaign_repository_ids.get(endpoint)
        if cached is not None and cached[1] > monotonic():
            return cached[0]
        try:
            response = await client.get(endpoint, headers=self._headers(token), follow_redirects=False)
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="campaign repository")
            repository = self._json_object(response, "repository")
        except (httpx.HTTPError, GithubClientResponseError) as exc:
            raise GithubCampaignPaginationError("repository identity unavailable") from exc

        repo_id, full_name = repository.get("id"), repository.get("full_name")
        if (type(repo_id) is not int or repo_id < 1 or not isinstance(full_name, str)
                or full_name.casefold() != endpoint.removeprefix("/repos/").casefold()):
            raise GithubCampaignPaginationError("repository identity invalid")
        cache = self._campaign_repository_ids
        if endpoint not in cache and len(cache) >= _CAMPAIGN_REPOSITORY_CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        cache[endpoint] = (str(repo_id), monotonic() + _CAMPAIGN_REPOSITORY_ID_TTL)
        return str(repo_id)

    async def _campaign_list(
        self, endpoint: str, params: dict[str, str], *, repository_endpoint: str | None = None,
        token: str | None = None, max_pages: int | None = MAX_LIST_PAGES,
    ) -> list[dict]:
        """Read complete campaign pages. Reject changed queries and unsafe links. ``max_pages=None`` reads to the end."""
        client = self._client()
        if repository_endpoint is None:
            repository_endpoint, tail = endpoint.rsplit("/", 1)
        else:
            tail = endpoint.removeprefix(f"{repository_endpoint}/")
        values, seen_pages = [], {("1", None)}
        next_url, expected_path, request_params = endpoint, endpoint, params
        try:
            for _ in count() if max_pages is None else range(max_pages):
                response = await client.get(next_url, params=request_params, headers=self._headers(token),
                                            follow_redirects=False)
                request_params = None
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=expected_path, label="campaign list")
                body = self._json_list(response, "campaign list")
                if not all(isinstance(value, dict) for value in body):
                    raise GithubClientResponseError("GitHub campaign list contained an invalid object")
                values.extend(body)
                link = response.links.get("next", {}).get("url")
                if not link:
                    return values

                # Validate before httpx can normalize an explicit default port.
                try:
                    candidate = urljoin(str(response.request.url), link)
                    parsed = urlsplit(candidate)
                except ValueError:
                    raise GithubCampaignPaginationError("invalid URL") from None
                if parsed.scheme != "https" or parsed.netloc.lower() != "api.github.com":
                    raise GithubCampaignPaginationError("origin changed")
                if "#" in link:
                    raise GithubCampaignPaginationError("fragment present")

                query = parse_qs(parsed.query, keep_blank_values=True)
                page, after = query.get("page", []), query.get("after", [])
                if (any(query.get(key) != [value] for key, value in params.items())
                        or query.keys() - params.keys() - {"page", "after"}
                        or len(page) != 1 or re.fullmatch(r"0*[1-9][0-9]*", page[0]) is None
                        or ("after" in query and (len(after) != 1 or not after[0]))):
                    raise GithubCampaignPaginationError("query changed")

                if parsed.path != endpoint:
                    numeric = re.fullmatch(rf"/repositories/([1-9][0-9]*)/{re.escape(tail)}", parsed.path)
                    if numeric is None:
                        raise GithubCampaignPaginationError("path changed")
                    repository_id = await self._campaign_repository_id(client, repository_endpoint, token=token)
                    if numeric[1] != repository_id:
                        raise GithubCampaignPaginationError("repository mismatch")

                page_key = (page[0].lstrip("0"), after[0] if after else None)
                if page_key in seen_pages:
                    raise GithubCampaignPaginationError("cycle detected")
                seen_pages.add(page_key)
                next_url, expected_path = candidate, parsed.path
            raise GithubCampaignPaginationError("bound exceeded")
        finally:
            if self._http is None:
                await client.aclose()

    async def list_milestones(self, owner: str, repo: str) -> list[dict]:
        values = await self._campaign_list(f"/repos/{owner}/{repo}/milestones",
                                           {"state": "all", "per_page": "100"})
        if not all(type(value.get("number")) is int and value["number"] > 0
                   and isinstance(value.get("title"), str) for value in values):
            raise GithubClientResponseError("GitHub milestone identity was invalid")
        if len({value["number"] for value in values}) != len(values):
            raise GithubClientResponseError("GitHub milestone pagination was inconsistent")
        return values

    async def list_milestone_issues(self, owner: str, repo: str, milestone: int) -> list[dict]:
        values = await self._campaign_list(f"/repos/{owner}/{repo}/issues",
            {"milestone": str(milestone), "state": "all", "per_page": "100"})
        issues = [value for value in values if "pull_request" not in value]
        for issue in issues:
            number, milestone_data, labels = issue.get("number"), issue.get("milestone"), issue.get("labels")
            if (type(number) is not int or number <= 0 or not isinstance(issue.get("title"), str)
                    or issue.get("state") not in {"open", "closed"}
                    or issue.get("html_url") != f"https://github.com/{owner}/{repo}/issues/{number}"
                    or not isinstance(milestone_data, dict) or milestone_data.get("number") != milestone
                    or not isinstance(labels, list)
                    or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels)):
                raise GithubClientResponseError("GitHub campaign issue identity was invalid")
        if len({issue["number"] for issue in issues}) != len(issues):
            raise GithubClientResponseError("GitHub campaign pagination was inconsistent")
        return issues

    async def label_exists(self, owner: str, repo: str, name: str) -> bool:
        """#2676: whether the repository has this label. GitHub also answers 404 for an unreadable repository."""
        endpoint = f"/repos/{owner}/{repo}/labels/{quote(name, safe='')}"
        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers(), follow_redirects=False)
            if response.status_code == 404:
                return False
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="label")
            found = self._json_object(response, "label").get("name")
            if not isinstance(found, str) or found.casefold() != name.casefold():
                raise GithubClientResponseError("GitHub label identity was invalid")
            return True
        finally:
            if self._http is None:
                await client.aclose()

    async def list_label_issues(self, owner: str, repo: str, label: str) -> list[dict]:
        """#1242:every issue carrying ``label`` in all states, across pages; pull requests are left out."""
        values = await self._campaign_list(f"/repos/{owner}/{repo}/issues",
            {"labels": label, "state": "all", "per_page": "100"})
        issues = [value for value in values if "pull_request" not in value]
        for issue in issues:
            number, labels = issue.get("number"), issue.get("labels")
            if (type(number) is not int or number <= 0 or not isinstance(issue.get("title"), str)
                    or issue.get("state") not in {"open", "closed"}
                    or issue.get("html_url") != f"https://github.com/{owner}/{repo}/issues/{number}"
                    or not isinstance(labels, list)
                    or not all(isinstance(value, dict) and isinstance(value.get("name"), str) for value in labels)
                    or label.casefold() not in {value["name"].casefold() for value in labels}):  # GitHub ignores case
                raise GithubClientResponseError("GitHub campaign issue identity was invalid")
        if len({issue["number"] for issue in issues}) != len(issues):
            raise GithubClientResponseError("GitHub campaign pagination was inconsistent")
        return issues

    async def list_ready_issues(self, owner: str, repo: str, label: str) -> list[dict]:
        """Read every page of the open issues with ``label``, without a limit. Pull requests are left out.

        The caller checks the rows: an issue that moved between two pages is in the list twice."""
        values = await self._campaign_list(f"/repos/{owner}/{repo}/issues",
            {"labels": label, "state": "open", "per_page": "100"}, max_pages=None)
        return [value for value in values if "pull_request" not in value]

    async def list_issues_updated_since(
        self, owner: str, repo: str, since: datetime, *, token: str | None = None,
    ) -> list[dict]:
        """Read a bounded repository issue window without depending on label or milestone names."""
        if "Authorization" not in self._headers(token):
            raise GithubClientResponseError("GitHub repository issue authentication was unavailable")
        cutoff = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
        values = await self._campaign_list(f"/repos/{owner}/{repo}/issues", {
            "since": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"), "state": "all", "per_page": "100",
        }, token=token)
        issues = [value for value in values if "pull_request" not in value]
        for issue in issues:
            number = issue.get("number")
            if (type(number) is not int or number <= 0 or issue.get("state") not in {"open", "closed"}
                    or issue.get("html_url") != f"https://github.com/{owner}/{repo}/issues/{number}"):
                raise GithubClientResponseError("GitHub repository issue identity was invalid")
        if len({issue["number"] for issue in issues}) != len(issues):
            raise GithubClientResponseError("GitHub repository issue pagination was inconsistent")
        return issues

    async def get_issue(
        self, owner: str, repo: str, number: int, *, token: str | None = None,
    ) -> dict | None:
        """Read one expected issue endpoint for explicitly published progress."""
        endpoint = f"/repos/{owner}/{repo}/issues/{number}"
        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers(token))
            if response.status_code == 404:
                return None
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="issue")
            issue = self._json_object(response, "issue")
            expected = f"https://github.com/{owner}/{repo}/issues/{number}"
            if (type(issue.get("number")) is not int or issue["number"] != number
                    or "pull_request" in issue
                    or str(issue.get("html_url", "")).casefold() != expected.casefold()):
                raise GithubClientResponseError("GitHub progress issue identity was invalid")
            return issue
        finally:
            if self._http is None:
                await client.aclose()

    async def get_issue_parent(self, owner: str, repo: str, number: int) -> dict | None:
        """Read a native GitHub parent in the current repository scope."""
        endpoint = f"/repos/{owner}/{repo}/issues/{number}/parent"
        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers())
            self._require_expected_response(response, endpoint=endpoint, label="issue parent")
            if response.status_code in {404, 410}:
                return None
            github_rate_limit_service.raise_for_status(response)
            parent = self._json_object(response, "issue parent")
            parent_number = parent.get("number")
            url = parent.get("html_url")
            if (
                type(parent_number) is not int or parent_number <= 0 or parent_number == number
                or not isinstance(url, str)
                or re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/[1-9][0-9]*", url) is None
                or url.rsplit("/", 1)[-1] != str(parent_number) or "pull_request" in parent
            ):
                raise GithubClientResponseError("GitHub issue parent identity was invalid")
            expected = f"https://github.com/{owner}/{repo}/issues/{parent_number}"
            return parent if url.lower() == expected.lower() else None
        finally:
            if self._http is None:
                await client.aclose()

    async def update_issue_difficulty_labels(
        self, owner: str, repo: str, number: int, *,
        previous: set[str], requested: str, token: str | None = None,
    ) -> None:
        """Change only the difficulty labels observed on the exact issue."""
        endpoint = f"/repos/{owner}/{repo}/issues/{number}/labels"
        headers = self._headers(token)
        client = self._client()
        try:
            if requested not in previous:
                response = await client.post(endpoint, headers=headers, json={"labels": [requested]})
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=endpoint, label="issue labels")
            for name in sorted(previous - {requested}):
                label_endpoint = f"{endpoint}/{quote(name, safe='')}"
                response = await client.delete(label_endpoint, headers=headers)
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=label_endpoint, label="issue label removal")
        finally:
            if self._http is None:
                await client.aclose()

    async def last_reopened_at(self, owner: str, repo: str, number: int) -> datetime | None:
        """Return when the exact issue was last reopened, or None when GitHub lists no reopening."""
        body = await self._graphql(
            "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { "
            "nameWithOwner issue(number: $number) { number timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { "
            "nodes { ... on ReopenedEvent { createdAt } } } } } }",
            {"owner": owner, "name": repo, "number": number},
        )
        try:
            repository = body["data"]["repository"]
            issue = repository["issue"]
            events = issue["timelineItems"]["nodes"]
            if (repository["nameWithOwner"].casefold() != f"{owner}/{repo}".casefold()
                    or type(issue["number"]) is not int or issue["number"] <= 0 or issue["number"] != number
                    or not isinstance(events, list) or len(events) > 1):
                raise ValueError("unexpected issue")
            if not events:
                return None
            reopened_at = datetime.fromisoformat(events[0]["createdAt"])
            if reopened_at.tzinfo is None:
                raise ValueError("no time zone")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise GithubClientResponseError("GitHub reopening answer was invalid") from error
        return reopened_at

    async def close_issue(self, owner: str, repo: str, number: int) -> None:
        """Close the exact repository issue as completed."""
        endpoint = f"/repos/{owner}/{repo}/issues/{number}"
        client = self._client()
        try:
            response = await client.patch(endpoint, headers=self._headers(),
                json={"state": "closed", "state_reason": "completed"})
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="issue close")
            issue = self._json_object(response, "issue close")
            if (type(issue.get("number")) is not int or issue["number"] != number
                    or "pull_request" in issue or issue.get("state") != "closed"
                    or issue.get("html_url") != f"https://github.com/{owner}/{repo}/issues/{number}"):
                raise GithubClientResponseError("GitHub issue close response was invalid")
        finally:
            if self._http is None:
                await client.aclose()

    async def get_pull(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        token: str | None = None,
    ) -> dict:
        client = self._client()
        try:
            resp = await client.get(
                f"/repos/{owner}/{repo}/pulls/{pr_number}",
                headers=self._headers(token),
            )
            github_rate_limit_service.raise_for_status(resp)
            return self._json_object(resp, "pull request")
        finally:
            if self._http is None:
                await client.aclose()

    async def list_pull_files(
        self, owner: str, repo: str, pr_number: int, changed_files: int, *, token: str | None = None,
    ) -> list[GithubPullFile]:
        """Only return a complete list, bounded by the aggregate count and GitHub's file limit."""
        if type(changed_files) is not int or not 0 <= changed_files <= MAX_PULL_FILES:
            raise GithubClientResponseError("GitHub pull file count is unavailable or above the limit")
        endpoint = f"/repos/{owner}/{repo}/pulls/{pr_number}/files"
        client = self._client()
        files: dict[str, GithubPullFile] = {}
        try:
            for offset in range(0, changed_files, 100):
                response = await client.get(endpoint, params={"per_page": 100, "page": offset // 100 + 1},
                                            headers=self._headers(token))
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=endpoint, label="pull files")
                rows = self._json_list(response, "pull files")
                if len(rows) != min(100, changed_files - offset):
                    raise GithubClientResponseError("GitHub pull file list is incomplete")
                for row in rows:
                    if not isinstance(row, dict):
                        raise GithubClientResponseError("GitHub pull file was invalid")
                    path = self._git_path(row.get("filename"))
                    additions, deletions = row.get("additions"), row.get("deletions")
                    if path in files or any(type(value) is not int or value < 0 for value in (additions, deletions)):
                        raise GithubClientResponseError("GitHub pull file totals were invalid")
                    files[path] = GithubPullFile(path, additions + deletions)
            return list(files.values())
        finally:
            if self._http is None:
                await client.aclose()

    async def get_attribute_blob(
        self, owner: str, repo: str, sha: str, *, token: str | None = None,
    ) -> bytes:
        """Read a bounded regular .gitattributes blob selected from the exact head tree."""
        requested_sha = self._git_sha(sha, "attribute blob request")
        endpoint = f"/repos/{owner}/{repo}/git/blobs/{requested_sha}"
        client = self._client()
        try:
            async with client.stream("GET", endpoint, headers=self._headers(token)) as response:
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=endpoint, label="attribute blob")
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    raw.extend(chunk)
                    if len(raw) > 2 * MAX_ATTRIBUTE_BYTES:
                        raise GithubClientResponseError("GitHub attribute blob response was too large")
            return self._decode_attribute_blob(raw, requested_sha)
        finally:
            if self._http is None:
                await client.aclose()

    @staticmethod
    def _decode_attribute_blob(raw: bytearray, sha: str) -> bytes:
        try:
            body = json.loads(raw)
            if (not isinstance(body, dict) or body.get("sha") != sha or body.get("encoding") != "base64"
                    or type(body.get("size")) is not int or not 0 <= body["size"] <= MAX_ATTRIBUTE_BYTES):
                raise ValueError
            data = base64.b64decode("".join(body["content"].split()), validate=True)
            if len(data) != body["size"]:
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise GithubClientResponseError("GitHub attribute blob was invalid") from None
        return data

    async def get_ref(
        self,
        owner: str,
        repo: str,
        head: str,
        *,
        token: str | None,
    ) -> dict | None:
        client = self._client()
        encoded_ref = quote(f"heads/{head}", safe="")
        try:
            response = await client.get(
                f"/repos/{owner}/{repo}/git/ref/{encoded_ref}",
                headers=self._headers(token),
            )
            if response.status_code == 404:
                return None
            github_rate_limit_service.raise_for_status(response)
            return self._json_object(response, "git ref")
        finally:
            if self._http is None:
                await client.aclose()

    async def _read_git_object(
        self, endpoint: str, *, token: str | None, label: str,
        params: dict[str, int | str] | None = None, max_response_bytes: int | None = None,
    ) -> dict:
        if max_response_bytes is not None:
            return await self.read_test_evidence_object(
                endpoint, token=token, params=params, max_bytes=max_response_bytes,
            )
        client = self._client()
        try:
            response = await client.get(endpoint, params=params, headers=self._headers(token))
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label=label)
            return self._json_object(response, label)
        finally:
            if self._http is None:
                await client.aclose()

    async def get_commit_snapshot(
        self,
        owner: str,
        repo: str,
        sha: str,
        *,
        token: str | None,
        max_response_bytes: int | None = None,
    ) -> GithubCommitSnapshot:
        requested_sha = self._git_sha(sha, "commit request")
        endpoint = f"/repos/{owner}/{repo}/git/commits/{requested_sha}"
        body = await self._read_git_object(
            endpoint, token=token, label="commit", max_response_bytes=max_response_bytes,
        )
        response_sha = self._git_sha(body.get("sha"), "commit response")
        if response_sha != requested_sha:
            raise GithubClientResponseError("GitHub commit response did not match the requested SHA")
        tree = body.get("tree")
        if not isinstance(tree, dict):
            raise GithubClientResponseError("GitHub commit response did not contain tree metadata")
        return GithubCommitSnapshot(
            sha=response_sha,
            tree_sha=self._git_sha(tree.get("sha"), "commit tree"),
        )

    async def get_commit_parents(
        self, owner: str, repo: str, sha: str, *, token: str | None = None,
    ) -> tuple[str, ...]:
        """Read the ordered parents of the exact requested commit."""
        requested_sha = self._git_sha(sha, "commit request")
        endpoint = f"/repos/{owner}/{repo}/git/commits/{requested_sha}"
        body = await self._read_git_object(endpoint, token=token, label="commit")
        if self._git_sha(body.get("sha"), "commit response") != requested_sha:
            raise GithubClientResponseError("GitHub commit response did not match the requested SHA")
        parents = body.get("parents")
        if not isinstance(parents, list) or any(not isinstance(parent, dict) for parent in parents):
            raise GithubClientResponseError("GitHub commit response did not contain valid parents")
        return tuple(self._git_sha(parent.get("sha"), "commit parent") for parent in parents)

    async def is_commit_ancestor(
        self, owner: str, repo: str, ancestor: str, descendant: str, *, token: str | None = None,
    ) -> bool:
        """Prove ancestry from an exact, bounded comparison response. GitHub answers with its own spelling of a name."""
        ancestor = self._git_sha(ancestor, "ancestor request")
        descendant = self._git_sha(descendant, "descendant request")
        endpoint = f"/repos/{owner}/{repo}/compare/{ancestor}...{descendant}"
        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers(token))
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="comparison")
            body = self._json_object(response, "comparison")
            base, common = (body.get(name) for name in
                            ("base_commit", "merge_base_commit"))
            if not all(isinstance(value, dict) for value in (base, common)):
                raise GithubClientResponseError("GitHub comparison identities were missing")
            binding_url = body.get("url")
            if not isinstance(binding_url, str):
                raise GithubClientResponseError("GitHub comparison binding was missing")
            try:
                binding = urlsplit(binding_url)
            except ValueError:
                raise GithubClientResponseError("GitHub comparison binding was malformed") from None
            if (binding.scheme != "https" or binding.netloc != "api.github.com"
                    or binding.path.lower() != endpoint.lower() or binding.query or binding.fragment
                    or base.get("sha") != ancestor):
                raise GithubClientResponseError("GitHub comparison identities changed")
            status = body.get("status")
            if not isinstance(status, str) or status not in {"ahead", "behind", "diverged", "identical"}:
                raise GithubClientResponseError("GitHub comparison status was unknown")
            common_sha = self._git_sha(common.get("sha"), "comparison merge base")
            return status in {"ahead", "identical"} and common_sha == ancestor
        finally:
            if self._http is None:
                await client.aclose()

    async def get_merge_base(
        self, owner: str, repo: str, base: str, head: str, *, token: str,
    ) -> str:
        """The merge base of two commits, from an exact, bounded comparison response (#1030)."""
        base = self._git_sha(base, "merge base request")
        head = self._git_sha(head, "merge head request")
        endpoint = f"/repos/{owner}/{repo}/compare/{base}...{head}"
        client = self._client()
        try:
            response = await client.get(endpoint, headers=self._headers(token))
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="comparison")
            body = self._json_object(response, "comparison")
            base_commit, common = (body.get(name) for name in ("base_commit", "merge_base_commit"))
            if not all(isinstance(value, dict) for value in (base_commit, common)):
                raise GithubClientResponseError("GitHub comparison identities were missing")
            binding_url = body.get("url")
            if not isinstance(binding_url, str):
                raise GithubClientResponseError("GitHub comparison binding was missing")
            try:
                binding = urlsplit(binding_url)
            except ValueError:
                raise GithubClientResponseError("GitHub comparison binding was malformed") from None
            if (binding.scheme != "https" or binding.netloc != "api.github.com"
                    or binding.path != endpoint or binding.query or binding.fragment
                    or base_commit.get("sha") != base):
                raise GithubClientResponseError("GitHub comparison identities changed")
            status = body.get("status")
            if not isinstance(status, str) or status not in {"ahead", "behind", "diverged", "identical"}:
                raise GithubClientResponseError("GitHub comparison status was unknown")
            return self._git_sha(common.get("sha"), "comparison merge base")
        finally:
            if self._http is None:
                await client.aclose()

    async def get_recursive_tree(
        self,
        owner: str,
        repo: str,
        tree_sha: str,
        *,
        token: str | None,
        max_response_bytes: int | None = None,
    ) -> dict[str, GithubTreeEntry]:
        requested_sha = self._git_sha(tree_sha, "tree request")
        endpoint = f"/repos/{owner}/{repo}/git/trees/{requested_sha}"
        body = await self._read_git_object(
            endpoint, token=token, label="tree", params={"recursive": "1"},
            max_response_bytes=max_response_bytes,
        )
        response_sha = self._git_sha(body.get("sha"), "tree response")
        if response_sha != requested_sha:
            raise GithubClientResponseError(
                "GitHub tree response did not match the requested SHA"
            )
        if body.get("truncated") is not False:
            raise GithubClientResponseError(
                "GitHub recursive tree response was truncated or inconclusive"
            )
        raw_entries = body.get("tree")
        if not isinstance(raw_entries, list):
            raise GithubClientResponseError(
                "GitHub tree response did not contain an entry list"
            )
        entries: dict[str, GithubTreeEntry] = {}
        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict):
                raise GithubClientResponseError(
                    "GitHub tree response contained a non-object entry"
                )
            path = self._git_path(raw_entry.get("path"))
            mode = raw_entry.get("mode")
            object_type = raw_entry.get("type")
            if (
                not isinstance(mode, str)
                or not isinstance(object_type, str)
                or mode not in _GIT_ENTRY_MODES.get(object_type, set())
            ):
                raise GithubClientResponseError(
                    "GitHub tree entry mode or object type was invalid"
                )
            entry = GithubTreeEntry(
                path=path,
                mode=mode,
                object_type=object_type,
                sha=self._git_sha(raw_entry.get("sha"), "tree entry"),
            )
            existing = entries.get(path)
            if existing is not None and existing != entry:
                raise GithubClientResponseError(
                    "GitHub tree response contained conflicting duplicate paths"
                )
            entries[path] = entry
        return entries

    async def get_repository(
        self,
        owner: str,
        repo: str,
        *,
        token: str | None = None,
    ) -> dict:
        client = self._client()
        try:
            response = await client.get(
                f"/repos/{owner}/{repo}",
                headers=self._headers(token),
            )
            github_rate_limit_service.raise_for_status(response)
            return self._json_object(response, "repository")
        finally:
            if self._http is None:
                await client.aclose()

    async def resolve_repository(
        self, owner: str, repo: str, *, token: str | None = None, before_request: Callable[[], None] = lambda: None,
    ) -> tuple[int, str] | None:
        """The number and the current name of the repository, or ``None`` when GitHub does not show one.

        GitHub redirects an old name to the number. Every other address is refused, because the token goes along.
        ``before_request`` runs before each of the one or two requests, and can refuse it with an error.
        """
        if not is_repository_name(f"{owner}/{repo}"):
            raise ValueError("Invalid repository name")
        client = self._client()
        endpoint, number = f"/repos/{owner}/{repo}", None
        try:
            before_request()
            response = await client.get(endpoint, headers=self._headers(token), follow_redirects=False)
            if response.is_redirect:
                target = _REPOSITORY_BY_NUMBER_RE.fullmatch(response.headers.get("location", ""))
                if target is None:
                    raise GithubClientResponseError("Unsafe GitHub repository redirect")
                endpoint, number = target[1], int(target[2])
                before_request()
                response = await client.get(endpoint, headers=self._headers(token), follow_redirects=False)
            if response.status_code == 404:
                return None
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="repository")
            repository = self._json_object(response, "repository")
        finally:
            if self._http is None:
                await client.aclose()
        found, name = repository.get("id"), repository.get("full_name")
        if (not is_positive_int(found) or not is_repository_name(name)
                or (found != number if number is not None else name.lower() != f"{owner}/{repo}".lower())):
            raise GithubClientResponseError("GitHub repository identity was invalid")
        return found, name

    @asynccontextmanager
    async def test_evidence_session(self):
        """Share connections across the bounded reads of one suite observation."""
        client = self._client()
        try:
            yield GithubClient(http=client, token=self._token)
        finally:
            if self._http is None:
                await client.aclose()

    @staticmethod
    def _test_evidence_path(endpoint: str) -> None:
        if (
            re.fullmatch(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", endpoint) is None
            or any(part in {".", ".."} for part in endpoint.split("/"))
        ):
            raise GithubClientResponseError("Invalid GitHub test evidence endpoint")

    @staticmethod
    async def _read_bounded_test_bytes(response: httpx.Response, max_bytes: int) -> bytes:
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise GithubClientResponseError("Unexpected content encoding for test evidence")
        try:
            declared_size = int(response.headers.get("content-length", "0"))
        except ValueError:
            raise GithubClientResponseError("Invalid test evidence content length") from None
        if not 0 <= declared_size <= max_bytes:
            raise GithubClientResponseError("Test evidence exceeds the byte limit")
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
            if len(body) + len(chunk) > max_bytes:
                raise GithubClientResponseError("Test evidence exceeds the byte limit")
            body.extend(chunk)
        return bytes(body)

    async def read_test_evidence_object(
        self, endpoint: str, *, token: str | None, max_bytes: int = 2 * 1024 * 1024,
        params: dict[str, int | str] | None = None,
    ) -> dict:
        """Read a bounded JSON object from the indicated GitHub repository endpoint."""
        value = await self._read_test_evidence_json(endpoint, token, max_bytes, params)
        if not isinstance(value, dict):
            raise GithubClientResponseError("GitHub test evidence is not an object")
        return value

    async def read_suite_commit_page(
        self, owner: str, repo: str, head_sha: str, *, token: str | None,
    ) -> list[dict]:
        """Read one bounded history page anchored to an exact commit SHA."""
        sha = self._git_sha(head_sha, "suite history head")
        endpoint = f"/repos/{owner}/{repo}/commits"
        value = await self._read_test_evidence_json(endpoint, token, 4 * 1024 * 1024, {"sha": sha, "per_page": 100})
        if (not isinstance(value, list) or not 1 <= len(value) <= 100
                or any(not isinstance(commit, dict) for commit in value)):
            raise GithubClientResponseError("GitHub suite history page is invalid")
        return value

    async def _read_test_evidence_json(
        self, endpoint: str, token: str | None, max_bytes: int, params: dict[str, int | str] | None,
    ) -> object:
        self._test_evidence_path(endpoint)
        client = self._client()
        try:
            async with client.stream(
                "GET", f"{_GITHUB_API}{endpoint}", params=params,
                headers={**self._headers(token), "Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                github_rate_limit_service.raise_for_status(response)
                self._require_expected_response(response, endpoint=endpoint, label="test evidence")
                body = await self._read_bounded_test_bytes(response, max_bytes)
            return json.loads(body)
        except (ValueError, RecursionError):
            raise GithubClientResponseError("Invalid JSON in GitHub test evidence") from None
        finally:
            if self._http is None:
                await client.aclose()

    async def download_test_artifact_zip(
        self, endpoint: str, *, token: str, max_bytes: int,
    ) -> bytes:
        """Follow one validated signed storage redirect without authentication."""
        self._test_evidence_path(endpoint)
        client = self._client()
        try:
            async with client.stream(
                "GET", f"{_GITHUB_API}{endpoint}", headers={**self._headers(token), "Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                self._require_expected_response(response, endpoint=endpoint, label="test artifact")
                if response.status_code != 302:
                    github_rate_limit_service.raise_for_status(response)
                    raise GithubClientResponseError("GitHub did not issue an artifact redirect")
                location = response.headers.get("location", "")
            try:
                url = urlsplit(location)
                host = url.hostname or ""
                allowed_host = (
                    re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", host)
                    or host.endswith(".actions.githubusercontent.com")
                )
                safe = (
                    url.scheme == "https" and url.netloc.lower() == host
                    and allowed_host and url.path.startswith("/") and not url.fragment
                )
            except ValueError:
                safe = False
            if not safe:
                raise GithubClientResponseError("Unsafe GitHub artifact storage location")
            # Construct a request without the API client's headers or cookies.
            request = httpx.Request("GET", location, headers={"Accept-Encoding": "identity"})
            download = await client.send(request, auth=None, stream=True, follow_redirects=False)
            try:
                if download.status_code != 200:
                    raise GithubClientResponseError("GitHub artifact storage download failed")
                return await self._read_bounded_test_bytes(download, max_bytes)
            finally:
                await download.aclose()
        finally:
            if self._http is None:
                await client.aclose()

    async def sample_workflow_jobs(
        self, owner: str, repo: str, branch: str,
    ) -> list[tuple[str, str]]:
        """Observe a small job-name sample for optional setup suggestions."""
        client = self._client()
        prefix = f"/repos/{owner}/{repo}/actions"

        async def sample(endpoint: str, key: str, params: dict[str, int | str]) -> list:
            response = await client.get(endpoint, params=params, headers=self._headers())
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint=endpoint, label="workflow sample")
            values = self._json_object(response, "workflow sample").get(key)
            if not isinstance(values, list):
                raise GithubClientResponseError("GitHub workflow sample was not a list")
            return values

        try:
            runs = await sample(f"{prefix}/runs", "workflow_runs", {
                "branch": branch, "status": "completed", "per_page": 12,
            })
            workflows: dict[int, tuple[int, str]] = {}
            for run in runs[:12]:
                if not isinstance(run, dict):
                    continue
                run_id, workflow_id, name = run.get("id"), run.get("workflow_id"), run.get("name")
                if type(run_id) is int and run_id > 0 and type(workflow_id) is int and isinstance(name, str):
                    workflows.setdefault(workflow_id, (run_id, name))
                if len(workflows) == 4:
                    break
            sources = list(workflows.values())
            job_pages = await asyncio.gather(
                *(sample(f"{prefix}/runs/{run_id}/jobs", "jobs", {"per_page": 50})
                  for run_id, _ in sources),
                return_exceptions=True,
            )
            return [
                (workflow, job["name"])
                for (_, workflow), jobs in zip(sources, job_pages, strict=True)
                if isinstance(jobs, list)
                for job in jobs[:50]
                if isinstance(job, dict) and isinstance(job.get("name"), str)
                and job.get("conclusion") in ("success", "failure")
            ]
        finally:
            if self._http is None:
                await client.aclose()

    async def list_pulls_for_head(
        self,
        owner: str,
        repo: str,
        *,
        head: str,
        base: str | None = None,
        state: str = "all",
        token: str,
    ) -> list[dict]:
        client = self._client()
        endpoint = f"/repos/{owner}/{repo}/pulls"
        params = {
            "head": head,
            "state": state,
            "per_page": "100",
        }
        if base is not None:
            params["base"] = base
        pulls: list[dict] = []
        seen_urls: set[str] = set()
        next_url: str | None = endpoint
        first = True
        pages_fetched = 0
        try:
            while next_url is not None:
                pages_fetched += 1
                if pages_fetched > MAX_LIST_PAGES:
                    raise GithubClientResponseError(
                        "GitHub pull pagination bound exceeded"
                    )
                if first:
                    response = await client.get(
                        next_url,
                        params=params,
                        headers=self._headers(token),
                    )
                    first = False
                else:
                    response = await client.get(
                        next_url,
                        headers=self._headers(token),
                    )
                github_rate_limit_service.raise_for_status(response)
                current_url = str(response.request.url)
                if current_url in seen_urls:
                    raise GithubClientResponseError(
                        "GitHub pull pagination cycle detected"
                    )
                seen_urls.add(current_url)
                body = self._json_list(response, "pull list")
                if not all(isinstance(pull, dict) for pull in body):
                    raise GithubClientResponseError(
                        "GitHub pull list response contained a non-object"
                    )
                pulls.extend(body)
                next_link = response.links.get("next", {}).get("url")
                if not next_link:
                    next_url = None
                    continue
                candidate = response.request.url.join(next_link)
                parsed = urlsplit(str(candidate))
                query = parse_qs(parsed.query, keep_blank_values=True)
                expected_query = {key: [value] for key, value in params.items()}
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != "api.github.com"
                    or parsed.port is not None
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.path != endpoint
                    or any(query.get(key) != value for key, value in expected_query.items())
                ):
                    raise GithubClientResponseError(
                        "Unsafe GitHub pull pagination link"
                    )
                candidate_text = str(candidate)
                if candidate_text in seen_urls:
                    raise GithubClientResponseError(
                        "GitHub pull pagination cycle detected"
                    )
                next_url = candidate_text
            return pulls
        finally:
            if self._http is None:
                await client.aclose()

    async def create_pull(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool,
        token: str,
    ) -> dict:
        client = self._client()
        try:
            response = await client.post(
                f"/repos/{owner}/{repo}/pulls",
                headers=self._headers(token),
                json={
                    "title": title,
                    "head": head,
                    "base": base,
                    "body": body,
                    "draft": draft,
                },
            )
            github_rate_limit_service.raise_for_status(response)
            return self._json_object(response, "pull creation")
        finally:
            if self._http is None:
                await client.aclose()

    async def list_check_runs_for_ref(self, owner: str, repo: str, ref: str,
                                    *, token: str | None = None) -> list[dict]:
        client = self._client()
        try:
            return await observe_checks(
                client, self._headers(token), owner, repo, ref,
                status_check=github_rate_limit_service.raise_for_status,
            )
        finally:
            if self._http is None:
                await client.aclose()

    async def probe_check_runs(self, owner: str, repo: str, branch: str, *, token: str) -> None:
        """Read one check run of a branch, to learn whether this credential can read them. It returns nothing."""
        client = self._client()
        ref = quote(f"heads/{branch}", safe="")
        try:
            response = await client.get(
                f"/repos/{owner}/{repo}/commits/{ref}/check-runs",
                params={"per_page": 1}, headers=self._headers(token),
            )
            github_rate_limit_service.raise_for_status(response)
        finally:
            if self._http is None:
                await client.aclose()

    async def list_commit_statuses_for_ref(self, owner: str, repo: str, ref: str) -> list[dict]:
        sha = self._git_sha(ref, "commit status request")
        repository = f"/repos/{owner}/{repo}"
        return await self._campaign_list(
            f"{repository}/commits/{sha}/statuses", {"per_page": "100"},
            repository_endpoint=repository,
        )

    async def _graphql(self, query: str, variables: dict, *, token: str | None = None) -> dict:
        """Send one GraphQL request and return the full answer, which has no errors."""
        client = self._client()
        try:
            response = await client.post(
                "/graphql", headers=self._headers(token), follow_redirects=False,
                json={"query": query, "variables": variables},
            )
            github_rate_limit_service.raise_for_status(response)
            self._require_expected_response(response, endpoint="/graphql", label="GraphQL")
            body = self._json_object(response, "GraphQL")
            github_rate_limit_service.raise_for_graphql_limit(response, body)
            if body.get("errors"):
                raise GithubGraphqlError(body["errors"], response)
            return body
        finally:
            if self._http is None:
                await client.aclose()

    async def read_blocked_by(self, owner: str, repo: str, numbers: Sequence[int]) -> dict[int, dict | None]:
        """Read the "blocked by" links of at most 100 issues. The answer is raw; ``None`` is an issue without one."""
        if not 1 <= len(numbers) <= MAX_BLOCKED_BY_ISSUES or not all(map(is_positive_int, numbers)):
            raise ValueError("Between 1 and 100 positive issue numbers are required")
        # The numbers become part of the query text, so only checked integers get here.
        issues = " ".join(f"i{number}: issue(number: {number}) {{ {_BLOCKED_BY_FIELDS} }}" for number in numbers)
        body = await self._graphql(
            f"query($o: String!, $n: String!) {{ repository(owner: $o, name: $n) {{ {issues} }} }}",
            {"o": owner, "n": repo},
        )
        data = body.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repository, dict):
            raise GithubClientResponseError("GitHub issue links had no repository")
        answers = {number: repository.get(f"i{number}") for number in numbers}
        return {number: answer if isinstance(answer, dict) else None for number, answer in answers.items()}

    async def read_closing(
        self, owner: str, repo: str, numbers: Sequence[int], *, cursor: str | None = None, token: str | None = None,
    ) -> dict:
        """Read what closed or names at most 20 issues. The answer is raw. ``cursor``: a further page of one issue."""
        if not 1 <= len(numbers) <= MAX_CLOSING_ISSUES or not all(map(is_positive_int, numbers)):
            raise ValueError("Between 1 and 20 positive issue numbers are required")
        # As in ``read_blocked_by``, only checked integers become part of the query text.
        issues = " ".join(f"i{number}: issue(number: {number}) {{ ...closing }}" for number in numbers)
        body = await self._graphql(
            "query($o: String!, $n: String!, $c: String) { repository(owner: $o, name: $n) "
            f"{{ databaseId nameWithOwner {issues} }} }} {_CLOSING_FRAGMENTS}",
            {"o": owner, "n": repo, "c": cursor}, token=token,
        )
        data = body.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repository, dict):
            raise GithubClientResponseError("GitHub closing evidence had no repository")
        return repository

    async def get_commit_status_requirements(
        self, owner: str, repo: str, ref: str, pr_number: int, contexts: dict[str, str],
    ) -> dict[str, bool]:
        """Return only requirement flags bound to the input status, commit and repository."""
        sha = self._git_sha(ref, "commit status classification request")
        repository = f"{owner}/{repo}".casefold()
        node_ids = list(contexts)
        required = {}
        query = (
            "query($ids: [ID!]!, $pr: Int!) { nodes(ids: $ids) { ... on StatusContext { "
            "id context isRequired(pullRequestNumber: $pr) "
            "commit { oid repository { nameWithOwner } } } } }"
        )
        for start in range(0, len(node_ids), 100):
            batch = node_ids[start:start + 100]
            try:
                body = await self._graphql(query, {"ids": batch, "pr": pr_number})
            except GithubGraphqlError:
                continue
            data = body.get("data")
            nodes = data.get("nodes") if isinstance(data, dict) else None
            if not isinstance(nodes, list):
                continue
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                node_id, flag = node.get("id"), node.get("isRequired")
                if not isinstance(node_id, str) or node_id not in batch or type(flag) is not bool:
                    continue
                commit = node.get("commit")
                if (not isinstance(commit, dict) or commit.get("oid") != sha
                        or node.get("context") != contexts[node_id]):
                    continue
                source = commit.get("repository")
                source_name = source.get("nameWithOwner") if isinstance(source, dict) else None
                if isinstance(source_name, str) and source_name.casefold() == repository:
                    required[node_id] = flag
        return required

    async def get_combined_status_for_ref(self, owner: str, repo: str, ref: str) -> dict:
        client = self._client()
        try:
            resp = await client.get(
                f"/repos/{owner}/{repo}/commits/{ref}/status",
                headers=self._headers(),
            )
            github_rate_limit_service.raise_for_status(resp)
            return self._json_object(resp, "combined status")
        finally:
            if self._http is None:
                await client.aclose()

    async def mark_pull_ready_for_review(self, pull_node_id: str) -> dict:
        try:
            return await self._graphql(
                "mutation($pullRequestId: ID!) { "
                "markPullRequestReadyForReview(input: { pullRequestId: $pullRequestId }) { "
                "pullRequest { id } } }",
                {"pullRequestId": pull_node_id},
            )
        except GithubGraphqlError as exc:
            raise httpx.HTTPStatusError(
                str(exc.errors), request=exc.response.request, response=exc.response,
            ) from exc

    async def list_issue_comments(
        self, owner: str, repo: str, number: int, *, token: str | None = None, since: str | None = None,
    ) -> list[dict]:
        """The first 500 matching issue or pull request comments, oldest first."""
        client = self._client()
        try:
            comments: list[dict] = []
            for page in range(1, 6):
                params = {"per_page": "100", "page": str(page)}
                if since is not None:
                    params["since"] = since
                resp = await client.get(
                    f"/repos/{owner}/{repo}/issues/{number}/comments",
                    headers=self._headers(token), params=params,
                )
                github_rate_limit_service.raise_for_status(resp)
                batch = self._json_list(resp, "issue comments")
                comments.extend(row for row in batch if isinstance(row, dict))
                if len(batch) < 100:
                    break
            return comments
        finally:
            if self._http is None:
                await client.aclose()

    async def get_issue_comment(
        self, owner: str, repo: str, comment_id: int, *, token: str | None = None
    ) -> dict | None:
        client = self._client()
        try:
            resp = await client.get(
                f"/repos/{owner}/{repo}/issues/comments/{comment_id}", headers=self._headers(token),
            )
            if resp.status_code == 404:
                return None
            github_rate_limit_service.raise_for_status(resp)
            return self._json_object(resp, "issue comment")
        finally:
            if self._http is None:
                await client.aclose()

    async def create_issue(
        self, owner: str, repo: str, *, title: str, body: str,
        labels: list[str], milestone: int | None, token: str | None = None,
    ) -> dict:
        payload: dict[str, str | list[str] | int] = {"title": title, "body": body, "labels": labels}
        if milestone is not None:
            payload["milestone"] = milestone
        client = self._client()
        try:
            response = await client.post(
                f"/repos/{owner}/{repo}/issues", headers=self._headers(token), json=payload,
            )
            github_rate_limit_service.raise_for_status(response)
            return self._json_object(response, "design follow-up issue")
        finally:
            if self._http is None:
                await client.aclose()

    async def create_issue_comment(
        self, owner: str, repo: str, number: int, body: str, *, token: str | None = None
    ) -> dict:
        client = self._client()
        try:
            resp = await client.post(
                f"/repos/{owner}/{repo}/issues/{number}/comments", headers=self._headers(token), json={"body": body},
            )
            github_rate_limit_service.raise_for_status(resp)
            return self._json_object(resp, "issue comment")
        finally:
            if self._http is None:
                await client.aclose()

    async def update_issue_comment(
        self, owner: str, repo: str, comment_id: int, body: str, *, token: str | None = None
    ) -> dict:
        """Edit a comment by id. This is the only text the system edits; it never edits a PR or issue body."""
        client = self._client()
        try:
            resp = await client.patch(
                f"/repos/{owner}/{repo}/issues/comments/{comment_id}", headers=self._headers(token), json={"body": body},
            )
            github_rate_limit_service.raise_for_status(resp)
            return self._json_object(resp, "issue comment")
        finally:
            if self._http is None:
                await client.aclose()

    async def merge_pull(
        self, owner: str, repo: str, pr_number: int, *, expected_head_sha: str
    ) -> dict:
        client = self._client()
        try:
            resp = await client.put(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/merge",
                headers=self._headers(),
                json={"sha": expected_head_sha},
            )
            github_rate_limit_service.raise_for_status(resp)
            return confirmed_merge(self._json_object(resp, "merge"))
        finally:
            if self._http is None:
                await client.aclose()


github_client = GithubClient()
