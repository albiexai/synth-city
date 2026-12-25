"""The dependency gate of a dispatch round. Nothing calls it yet: the poll takes it with #3034."""
from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import TeamGithubScope
from app.services.dependency_facts import RequestRoom, load_facts, prove, read_target
from app.services.dependency_hold_service import load_waiting, release_held, store_decision
from app.services.dependency_rules import evaluate
from app.services.github_client import GithubClient
from app.services.issue_links_service import IssueLinks
from app.services.ready_list_service import ReadyList


class DependencyGate:
    async def evaluate_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient, ready: ReadyList,
        links: Mapping[int, IssueLinks],
    ) -> None:
        """Decide for every pending item of the scope, and release what a held one had reserved.

        ``links``: of the listed issues. The links of another issue are unread, and that holds an item that has not
        started. ``db`` must have no pending writes: this commits.
        """
        repository = f"{scope.repo_owner}/{scope.repo_name}".lower()
        # Links never hold a started item. When its issue cannot be read, nothing follows, also not that it may start.
        waiting = [item for item in await load_waiting(db, scope)
                   if not (item.started and item.issue_number in ready.unreadable)]
        if not waiting:
            return
        found = {}
        for item in waiting:
            issue, read = (repository, item.issue_number), links.get(item.issue_number)
            found[issue] = read if read and read.issue == issue else IssueLinks(issue, "unread", False, None, (), None)
        blockers = {blocker for each in found.values() for blocker in each.blockers}
        room = RequestRoom()  # one for the whole round
        target = await read_target(db, client, scope, room=room)
        proofs = await prove(db, client, scope, blockers, target, room=room)
        # Again, after the requests: a merge or new work can have come meanwhile.
        facts = await load_facts(db, blockers, target, proofs)
        await db.commit()
        for item in waiting:
            issue = repository, item.issue_number
            # The time of the oldest reading: a slow round with old links must not replace a later decision.
            evaluation = evaluate(issue, target, found[issue], None, facts, started=item.started,
                                  observed_at=ready.read_started_at)
            if await store_decision(db, item, evaluation, source="poll"):
                await release_held(db, scope, item, evaluation)
