"""The folders of factory-launched Supervisors. The Sessions and Plans pages leave them out."""

from collections.abc import Collection
import errno
import os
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
            checkouts.add(Path(os.path.realpath(repo_path)).parent / "supervisors" / str(actor_id))
    return frozenset(checkouts | {Path(os.path.realpath(checkout)) for checkout in checkouts})


async def supervisor_project_folders(db: AsyncSession) -> frozenset[str]:
    """Claude project folder names of every checkout a factory-launched Supervisor ever had."""
    return frozenset(claude_project_folder(checkout) for checkout in await supervisor_checkouts(db))


def in_supervisor_checkout(directory: str | None, checkouts: Collection[Path]) -> bool:
    """Whether a working directory is a Supervisor checkout or inside one. ``checkouts`` is supervisor_checkouts().

    The path as recorded counts, and the path it resolves to now: a subfolder can have become a link since.
    A directory that is unknown, relative, not a possible path or a link that loops could be any of them: it counts
    when there are any.
    """
    if not checkouts:
        return False
    if not directory or not os.path.isabs(directory):
        return True
    try:
        resolved = Path(os.path.realpath(directory))
        resolved.stat()
    except ValueError:  # a NUL or half a character, from a damaged record
        return True
    except OSError as error:
        if error.errno == errno.ELOOP:
            return True
    recorded = Path(os.path.normpath(directory))  # normalised, so that ".." cannot hide a foreign folder
    return any(path.is_relative_to(checkout) for path in (recorded, resolved) for checkout in checkouts)


def is_private_folder(folder: str, private: Collection[str]) -> bool:
    """Whether this is one of the ``private`` folders, or that of a worktree or subfolder of such a checkout."""
    return any(folder == name or folder.startswith(f"{name}-") for name in private)


async def forget_cached_summaries(db: AsyncSession) -> None:
    """Delete the cached session summaries of these folders. A summary is the first prompt of the conversation."""
    private = await supervisor_project_folders(db)
    cached = (await db.scalars(select(SessionCache.project_folder).distinct())).all()
    await db.execute(delete(SessionCache).where(
        SessionCache.project_folder.in_([folder for folder in cached if is_private_folder(folder, private)])))
