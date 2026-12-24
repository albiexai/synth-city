"""The Claude project folders of factory-launched Supervisors. The Sessions pages leave them out."""

from collections.abc import Collection
from pathlib import Path
import re

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import SessionCache, SupervisorSession, TeamGithubScope


def claude_project_folder(directory: Path) -> str:
    """The name of the project folder in which Claude Code records the sessions of a working directory."""
    return re.sub(r"[^A-Za-z0-9-]", "-", str(directory))


async def supervisor_checkouts(db: AsyncSession) -> frozenset[Path]:
    """Every checkout that a factory-launched Supervisor ever had, or will get from a launch that is under way.

    Each path is in it as it was recorded and as it resolves now: an old checkout can be gone or be a link by now.
    """
    rows = await db.execute(
        select(SupervisorSession.checkout_path, SupervisorSession.actor_id, TeamGithubScope.repo_path)
        .outerjoin(TeamGithubScope, TeamGithubScope.id == SupervisorSession.scope_id).distinct()
    )
    checkouts = set()
    for recorded, actor_id, repo_path in rows:
        if recorded:
            checkouts.add(Path(recorded))
        if repo_path:
            # A launch records its checkout only after the start. prepare_supervisor_checkout puts it here.
            checkouts.add(Path(repo_path).resolve().parent / "supervisors" / str(actor_id))
    return frozenset(checkouts | {checkout.resolve() for checkout in checkouts})


async def supervisor_project_folders(db: AsyncSession) -> frozenset[str]:
    """Claude project folder names of every checkout a factory-launched Supervisor ever had."""
    return frozenset(claude_project_folder(checkout) for checkout in await supervisor_checkouts(db))


def is_private_folder(folder: str, private: Collection[str]) -> bool:
    """Whether this is one of the ``private`` folders, or that of a worktree or subfolder of such a checkout."""
    return any(folder == name or folder.startswith(f"{name}-") for name in private)


async def forget_cached_summaries(db: AsyncSession) -> None:
    """Delete the cached session summaries of these folders. A summary is the first prompt of the conversation."""
    private = await supervisor_project_folders(db)
    cached = (await db.scalars(select(SessionCache.project_folder).distinct())).all()
    await db.execute(delete(SessionCache).where(
        SessionCache.project_folder.in_([folder for folder in cached if is_private_folder(folder, private)])))
