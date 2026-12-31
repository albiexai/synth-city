"""An issue with the ready label of this factory and of another one (#3543, design in #3219).

Labels decide which factory an issue belongs to. With both, neither side can know it. An issue that has not begun waits
until a person removes one of the labels. Work that has begun goes on, and the Leader hears of it once.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from hashlib import sha256

from sqlalchemy import select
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
