"""GitHub clients that respect the test-instance setting.

A test instance (``settings.test_instance``) must never contact GitHub. Its
clients use a transport that fails every request as a connection error, so
callers take their existing "GitHub unreachable" paths and no socket opens.
The separate campaign client reads fixed milestone data from the seed.
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

import httpx

from app.config import DEFAULT_GITHUB_API_BASE_URL, Settings

OFFLINE_MESSAGE = "GitHub access is disabled on a test instance"
logger = logging.getLogger(__name__)


class OfflineGithubTransport(httpx.AsyncBaseTransport):
    """Refuse every request without network access."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(OFFLINE_MESSAGE, request=request)


def github_http_client(base_url: str, config: Settings) -> httpx.AsyncClient:
    """Return the HTTP client for GitHub calls under ``config``."""
    if config.test_instance:
        return httpx.AsyncClient(
            base_url=base_url, timeout=30.0, transport=OfflineGithubTransport()
        )
    return httpx.AsyncClient(base_url=base_url, timeout=30.0)


def is_test_github_base(base_url: str, config: Settings) -> bool:
    if not config.test_instance:
        return False
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        return False
    return (
        url.scheme in {"http", "https"} and url.host in {"127.0.0.1", "::1"}
        and not (url.userinfo or url.query or url.fragment)
    )


def github_signin_http_client(base_url: str, config: Settings) -> httpx.AsyncClient:
    if is_test_github_base(base_url, config):
        return httpx.AsyncClient(base_url=base_url, timeout=30.0, trust_env=False)
    if config.test_instance:
        return github_http_client(DEFAULT_GITHUB_API_BASE_URL, config)
    return github_http_client(base_url, config)


def warn_ignored_github_api_base(config: Settings) -> None:
    if not config.test_instance and config.github_api_base_url != DEFAULT_GITHUB_API_BASE_URL:
        logger.warning("GITHUB_API_BASE_URL is ignored unless TEST_INSTANCE is enabled")


class OfflineCampaignClient:
    """Read fixed milestone data from the isolated test-instance seed."""

    def __init__(self, config: Settings, repositories: dict):
        if not config.test_instance:
            raise RuntimeError("Offline campaign data requires a test instance")
        self._repositories = copy.deepcopy(repositories)

    @classmethod
    def from_seed(cls, config: Settings):
        if not config.test_instance:
            raise RuntimeError("Offline campaign data requires a test instance")
        if not config.test_instance_root:
            return cls(config, {})
        repositories = {}
        try:
            path = Path(config.test_instance_root) / "campaign-backlog.json"
            with path.open("rb") as seed:
                raw = seed.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Campaign seed is too large")
            data = json.loads(raw)
            for row in data["repositories"]:
                key = (row["owner"], row["repo"])
                if key in repositories or not isinstance(row["milestones"], list) or not isinstance(row["issues"], list):
                    raise ValueError("Invalid campaign seed")
                repositories[key] = row
        except (OSError, ValueError, KeyError, TypeError):
            repositories = {}
        return cls(config, repositories)

    def _repo(self, owner, repo):
        row = self._repositories.get((owner, repo))
        if row is None or row.get("available") is not True:
            raise LookupError("Offline campaign backlog unavailable")
        return row

    async def get_repository(self, owner, repo, *, token=None):
        self._repo(owner, repo)
        return {"full_name": f"{owner}/{repo}", "default_branch": "main"}

    # What a decision about "blocked by" links asks. The seed has no numbers of repositories and no commits.
    async def resolve_repository(self, owner, repo, *, token=None, before_request=lambda: None):
        return None

    async def get_ref(self, owner, repo, head, *, token=None):
        return {"ref": f"refs/heads/{head}", "object": {"type": "commit", "sha": "0" * 40}}

    async def is_commit_ancestor(self, owner, repo, ancestor, descendant, *, token=None):
        return True  # a seeded merge is in every branch

    async def get_pull(self, owner, repo, number, *, token=None):
        return {}  # no clear answer: the seed has no pull requests

    async def label_exists(self, owner, repo, name):
        # The seed lists no labels of its own: a label exists when a seeded issue carries it.
        return bool(await self.list_label_issues(owner, repo, name))

    async def list_label_issues(self, owner, repo, label):
        wanted = label.casefold()  # GitHub ignores the case of a label's name
        return self._backlog(issue for issue in self._repo(owner, repo)["issues"]
                             if any(row["name"].casefold() == wanted for row in issue.get("labels", [])))

    @staticmethod
    def _backlog(selected):
        issues = copy.deepcopy(list(selected))
        for issue in issues:
            # Legacy seeds described open backlog issues without an explicit state.
            issue.setdefault("state", "open")
            if "blocked_by" in issue:
                issue["issue_dependencies_summary"] = {"total_blocked_by": len(issue["blocked_by"])}
        return issues

    async def read_blocked_by(self, owner, repo, numbers):
        """GraphQL's answer. ``blocked_by`` of a seeded issue names issues of its repository; one without a row stays
        unknown."""
        issues = {issue.get("number"): issue for issue in self._backlog(self._repo(owner, repo)["issues"])}

        def node(number):
            issue = issues.get(number)
            return issue and {"number": number, "title": issue.get("title"), "state": issue["state"],
                              "stateReason": issue.get("state_reason"),
                              "repository": {"databaseId": None, "nameWithOwner": f"{owner}/{repo}"}}

        def answer(number):
            blockers = issues[number].get("blocked_by", [])
            return {"number": number, "issueDependenciesSummary": {"totalBlockedBy": len(blockers)},
                    "blockedBy": {"totalCount": len(blockers), "pageInfo": {"hasNextPage": False},
                                  "nodes": [node(blocker) for blocker in blockers]}}

        return {number: answer(number) if number in issues else None for number in numbers}

    async def read_closing(self, owner, repo, numbers, *, cursor=None, token=None):
        def none():
            return {"pageInfo": {"hasNextPage": False}, "nodes": []}  # the seed has no pull requests

        return {"databaseId": None, "nameWithOwner": f"{owner}/{repo}"} | {
            f"i{number}": {"number": number, "closedByPullRequestsReferences": none(), "timelineItems": none()}
            for number in numbers}

    async def list_milestones(self, owner, repo):
        return copy.deepcopy(self._repo(owner, repo)["milestones"])

    async def get_issue(self, owner, repo, number):
        for issue in self._repo(owner, repo)["issues"]:
            if issue.get("number") == number:
                return copy.deepcopy(issue)
        raise LookupError("Offline campaign issue unavailable")

    async def list_milestone_issues(self, owner, repo, milestone):
        return self._backlog(issue for issue in self._repo(owner, repo)["issues"]
                             if issue.get("milestone", {}).get("number") == milestone)
