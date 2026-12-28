"""Rounds of the dependency gate for tests about something else: every pending item is ready and has no links."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.models.database import GithubWorkItem
from app.services.dependency_gate import GateRound
from app.services.dependency_hold_service import waiting_item
from app.services.dependency_rules import BaseTarget
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_workspace_service import github_workspace_service
from app.services.ready_list_service import ReadyList


def ready_issue(owner, repo, issue):
    """A complete row of the ready list. ``issue`` has the fields that the test needs."""
    return {"title": "Issue", "state": "open", "updated_at": "2026-07-04T00:00:00Z", "labels": [],
            "issue_dependencies_summary": {"total_blocked_by": 0}, **issue,
            "milestone": issue.get("milestone") and {"number": 1, **issue["milestone"]},
            "html_url": f"https://github.com/{owner}/{repo}/issues/{issue['number']}",
            "repository_url": f"https://api.github.com/repos/{owner}/{repo}"}


class ReadyClient:
    """The requests of the gate, for a fake GitHub with ``labeled(label)`` and ``get_issues_by_number``."""

    async def list_ready_issues(self, owner, repo, label):
        return [ready_issue(owner, repo, issue) for issue in await self.labeled(label)]

    async def get_issue(self, owner, repo, number):
        issue = (await self.get_issues_by_number(owner, repo, [number])).get(number)
        return issue and ready_issue(owner, repo, {"number": number, **issue})


class _Round:
    """The GitHub of the round. It answers the second reading of an issue; another request passes to ``client``."""

    def __init__(self, issues, client):
        self._issues, self._client = issues, client

    async def get_issue(self, _owner, _repo, number):
        return self._issues[number]

    def __getattr__(self, name):
        return getattr(self._client, name)


async def dispatch_ready(db, scope, slots, *, labels=None, details=None, client=None, read_at=None, **options):
    """``labels``: of each issue, beside the ready label. ``details``: other fields. Both by issue number.

    Rounds that run at the same time need the same ``read_at``. A round does not see an item with an older time.
    """
    pending = (await db.execute(select(GithubWorkItem.issue_number, GithubWorkItem.github_updated_at).where(
        GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "pending"))).all()
    repository = f"{scope.repo_owner}/{scope.repo_name}"
    now = read_at or datetime.utcnow() - timedelta(minutes=1)
    issues = {number: {
        "number": number, "title": f"Issue {number}", "state": "open", "milestone": None,
        "html_url": f"https://github.com/{repository}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repository}",
        "updated_at": (updated_at + timedelta(seconds=1)).replace(tzinfo=timezone.utc).isoformat(),
        "labels": [{"name": name} for name in [scope.dispatch_label, *(labels or {}).get(number, ())]],
        "issue_dependencies_summary": {"total_blocked_by": 0}, **(details or {}).get(number, {}),
    } for number, updated_at in pending}
    await db.execute(update(GithubWorkItem).where(
        GithubWorkItem.scope_id == scope.id, GithubWorkItem.dispatch_status == "pending",
    ).values(dependency_checked_at=now, updated_at=GithubWorkItem.updated_at))
    await db.commit()
    await github_dispatch_service.dispatch_pending(db, scope, slots, client=client, gate_round=GateRound(
        ReadyList(issues, {}, frozenset(), now), BaseTarget(repository.lower(), 1, "main", "e" * 40),
        _Round(issues, client)), **options)


async def claim_start(db, scope, item, **options):
    lease = await github_workspace_service.get_leased_workspace(db, item.id)
    return await github_dispatch_service._claim_dispatch_start(
        db, scope, item, checked=waiting_item(scope, item, lease), **options)
