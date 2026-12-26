"""The dependency gate of a dispatch round. The scheduler takes one, and production has none until DP-D17."""
from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import TeamGithubScope
from app.services.dependency_facts import RequestRoom, load_facts, prove, read_target
from app.services.dependency_hold_service import WaitingItem, load_waiting, release_held, store_decision
from app.services.dependency_rules import BaseTarget, evaluate
from app.services.github_client import GithubClient
from app.services.github_rate_limit_service import GithubRateLimited, github_rate_limit_service
from app.services.issue_links_service import IssueLinks, read_links, total_blocked_by
from app.services.operations_health_service import operations_health_service
from app.services.ready_list_service import ReadyList, absent_rows, read_ready_list
from app.services.session_recovery import recover_session

logger = logging.getLogger(__name__)


class DependencyGate:
    async def read_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient,
    ) -> tuple[ReadyList, dict[int, IssueLinks]]:
        """Read the ready list, and the links of its issues. ``db`` must have no pending writes: this commits."""
        await db.commit()  # no request runs in a transaction
        owner, name = scope.repo_owner, scope.repo_name
        ready = await read_ready_list(client, scope, absent=absent_rows(db, scope))
        return ready, await read_links(client, owner, name, {
            number: total_blocked_by(issue) for number, issue in ready.listed.items()})

    async def evaluate_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient, ready: ReadyList,
        links: Mapping[int, IssueLinks],
    ) -> None:
        """Decide for every pending item of the scope, and release what a held one had reserved.

        ``links``: of the listed issues. The links of another issue are unread, and that holds an item that has not
        started. ``db`` must have no pending writes: this commits. A failure is logged and holds or skips an item; only
        a REST limit of GitHub raises.
        """
        repository = f"{scope.repo_owner}/{scope.repo_name}".lower()
        waiting = await load_waiting(db, scope)  # this ends the transaction, so the finding has one of its own
        # Before the requests: a REST limit ends the round, and the finding must open or close in this very poll.
        await operations_health_service.record_unread_links(
            scope.id, _unread(waiting, ready, links), _links_paused_until(client))
        # Links never hold a started item. When its issue was not read, nothing follows, also not that it may start.
        waiting = [item for item in waiting
                   if not (item.started and ready.issue(item.issue_number) is None)]
        if not waiting:
            return
        found = {}
        for item in waiting:
            issue, read = (repository, item.issue_number), links.get(item.issue_number)
            found[issue] = read if read and read.issue == issue else IssueLinks(issue, "unread", False, None, (), None)
        blockers = {blocker for each in found.values() for blocker in each.blockers}
        room = RequestRoom()  # one for the whole round
        target, facts = BaseTarget(repository, None, scope.base_ref, None), None
        try:
            target = await read_target(db, client, scope, room=room)
            proofs = await prove(db, client, scope, blockers, target, room=room)
            # Again, after the requests: a merge or new work can have come meanwhile.
            facts = await load_facts(db, blockers, target, proofs)
            await db.commit()
        except GithubRateLimited:
            raise
        except Exception as error:  # noqa: BLE001 - the items without links can still start
            await _failed(db, "The facts", scope.id, error)
        for item in waiting:
            issue = repository, item.issue_number
            # The time of the oldest reading: a slow round with old links must not replace a later decision.
            options = {"started": item.started, "observed_at": ready.read_started_at}
            links, evaluation = found[issue], None
            if facts is not None:
                try:
                    evaluation = evaluate(issue, target, links, None, facts, **options)
                except Exception as error:  # noqa: BLE001 - one bad item must not stop the others
                    await _failed(db, f"Issue {item.issue_number}", scope.id, error)
            if evaluation is None:
                # Only a confirmed count of 0 and no mark let the item go. Everything else is unread, and that holds.
                if links.status != "read" or not links.complete or links.total != 0:
                    links = IssueLinks(issue, "unread", False, links.total, (), None)
                evaluation = evaluate(issue, target, links, None, {}, **options,
                                      mark_event_id=item.reservation.mark_event_id)
            try:
                if await store_decision(db, item, evaluation, source="poll"):
                    await release_held(db, scope, item, evaluation)
            except GithubRateLimited:
                raise
            except Exception as error:  # noqa: BLE001 - without a stored decision the item does not start
                await _failed(db, f"The decision for issue {item.issue_number}", scope.id, error)


def _unread(waiting: Collection[WaitingItem], ready: ReadyList, links: Mapping[int, IssueLinks]) -> set[int]:
    """The waiting issues whose links this round tried to read and could not.

    It does not ask for the links of an issue that lost its label, so such an issue is not one of them.
    """
    return {number for number in (item.issue_number for item in waiting)
            if number in ready.unreadable
            or number in ready.listed and (number not in links or links[number].status != "read")}


def _links_paused_until(client: GithubClient) -> datetime | None:
    """The end of a known GraphQL cooldown of the credential that reads the links."""
    if isinstance(client, GithubClient):  # the client of the test instance sends nothing
        try:
            github_rate_limit_service.require_available(client._headers().get("Authorization"), resource="graphql")
        except GithubRateLimited as limited:
            return limited.retry_at
    return None


async def _failed(db: AsyncSession, what: str, scope_id: int, error: Exception) -> None:
    """Log only the type: the text of an error can hold a request or text from GitHub."""
    logger.warning("%s of scope %s could not be evaluated: %s", what, scope_id, type(error).__name__)
    await recover_session(db, error, discard=True)
