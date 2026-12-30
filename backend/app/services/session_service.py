"""Service for managing Claude Code session transcripts.

Session parsing logic adapted from claude-code-transcripts by Simon Willison
https://github.com/simonw/claude-code-transcripts
Licensed under Apache 2.0
"""
import errno
import json
import hashlib
import os
import stat
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import aiofiles

from app.models.database import SessionCache
from app.models.schemas import (
    SessionSummary, SessionDetail, SessionProject,
    SessionConversation, SessionMessage, ContentBlock,
    SessionStatsResponse, SessionListResponse, SessionProjectListResponse,
    SessionDetailResponse
)
from app.services.supervisor_sessions.private_folders import is_private_folder, supervisor_project_folders
from app.utils.path_utils import get_claude_projects_dir, get_project_display_name


def _is_one_name(name: str) -> bool:
    return name not in ("", ".", "..") and "/" not in name


def _own_child(parent: Path, name: str) -> Optional[Path]:
    """``parent / name``, or ``None`` when it is missing, a symbolic link, or not one path component.

    ``parent`` is a real path. So the result is a real path in it, whatever the request put into ``name``.
    """
    if not _is_one_name(name):
        return None
    try:
        return None if stat.S_ISLNK((parent / name).lstat().st_mode) else parent / name
    except (OSError, ValueError):
        return None


def _open_transcript(path: str, flags: int) -> int:
    """An opener for ``open``. A link that took the place of the transcript or of its folder counts as missing."""
    try:
        folder = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return os.open(os.path.basename(path), flags | os.O_NOFOLLOW, dir_fd=folder)
        finally:
            os.close(folder)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise FileNotFoundError(errno.ENOENT, "Session not found") from None
        raise


class SessionService:
    """Service for session transcript management."""

    CACHE_TTL_MINUTES = 60  # file_hash handles invalidation; TTL is just a safety net
    PROMPTS_PER_PAGE = 5

    def __init__(self, db: Optional[AsyncSession] = None):
        self.db = db
        self.projects_dir = get_claude_projects_dir()
        self._private: Optional[frozenset[str]] = None  # read once for each request

    # === What may be shown ===

    async def _visible_folder(self, name: str) -> Optional[Path]:
        """The one check before each list, scan, cache access and direct read of a project folder.

        ``None`` for a folder that is missing, not directly in the projects folder, a link, or a Supervisor's.
        Without a database nobody can tell whose folder it is, so none is visible.
        """
        folder = _own_child(self.projects_dir.resolve(), name) if self.db else None
        if folder is None or not folder.is_dir():
            return None
        # Read after the folder was found: a Supervisor's launch is committed before its folder exists.
        if self._private is None:
            self._private = await supervisor_project_folders(self.db)
        return None if is_private_folder(folder.name, self._private) else folder

    async def _visible_folders(self) -> List[Path]:
        names = [entry.name for entry in self.projects_dir.iterdir()]
        return [folder for name in names if (folder := await self._visible_folder(name))]

    async def _visible_transcript(self, project_folder: str, session_id: str) -> Optional[Path]:
        """The check directly before a transcript is read or its summary is used."""
        folder = await self._visible_folder(project_folder) if _is_one_name(session_id) else None
        return _own_child(folder, f"{session_id}.jsonl") if folder else None

    @staticmethod
    def _transcripts(folder: Path) -> List[Path]:
        """The transcripts of a visible folder. Those of subagents are in folders below it and are left out."""
        return [path for entry in folder.glob("*.jsonl")
                if _is_one_name(entry.name.removesuffix(".jsonl")) and (path := _own_child(folder, entry.name))]

    # === Cache Management ===

    async def get_file_hash(self, filepath: Path) -> str:
        """Calculate file hash for cache invalidation."""
        stat = filepath.stat()
        return hashlib.md5(
            f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ino}".encode(),
            usedforsecurity=False,
        ).hexdigest()

    async def get_cached_summary(self, session_id: str, project_folder: str) -> Optional[SessionSummary]:
        """Get session summary from cache if valid."""
        filepath = await self._visible_transcript(project_folder, session_id)
        if filepath is None:
            return None

        result = await self.db.execute(
            select(SessionCache).where(
                SessionCache.session_id == session_id,
                SessionCache.project_folder == project_folder,
            )
        )
        cache_entry = result.scalar_one_or_none()

        if not cache_entry:
            return None

        # Check if cache is stale (cached_at is stored naive-UTC in SQLite)
        cached_at = cache_entry.cached_at.replace(tzinfo=timezone.utc) if cache_entry.cached_at.tzinfo is None else cache_entry.cached_at
        if datetime.now(timezone.utc) - cached_at > timedelta(minutes=self.CACHE_TTL_MINUTES):
            return None

        # Check if file changed
        file_hash = await self.get_file_hash(filepath)
        if file_hash != cache_entry.file_hash:
            return None

        return SessionSummary(
            id=cache_entry.session_id,
            project_folder=cache_entry.project_folder,
            project_name=cache_entry.project_name,
            summary=cache_entry.summary,
            modified_at=cache_entry.modified_at.isoformat(),
            size_bytes=cache_entry.size_bytes,
            total_messages=cache_entry.total_messages,
            total_tool_calls=cache_entry.total_tool_calls,
        )

    async def save_to_cache(self, summary: SessionSummary, filepath: Path):
        """Save session summary to cache."""
        if await self._visible_transcript(summary.project_folder, summary.id) is None:
            return

        file_hash = await self.get_file_hash(filepath)

        # Upsert cache entry (session_id has a unique constraint)
        result = await self.db.execute(
            select(SessionCache).where(
                SessionCache.session_id == summary.id,
            )
        )
        cache_entry = result.scalar_one_or_none()

        if cache_entry:
            cache_entry.project_folder = summary.project_folder
            cache_entry.project_name = summary.project_name
            cache_entry.summary = summary.summary
            cache_entry.modified_at = datetime.fromisoformat(summary.modified_at)
            cache_entry.size_bytes = summary.size_bytes
            cache_entry.total_messages = summary.total_messages
            cache_entry.total_tool_calls = summary.total_tool_calls
            cache_entry.cached_at = datetime.now(timezone.utc)
            cache_entry.file_hash = file_hash
        else:
            cache_entry = SessionCache(
                session_id=summary.id,
                project_folder=summary.project_folder,
                project_name=summary.project_name,
                summary=summary.summary,
                modified_at=datetime.fromisoformat(summary.modified_at),
                size_bytes=summary.size_bytes,
                total_messages=summary.total_messages,
                total_tool_calls=summary.total_tool_calls,
                file_hash=file_hash,
            )
            self.db.add(cache_entry)

        await self.db.commit()

    # === JSONL Parsing ===

    def extract_text_from_content(self, content: Any) -> str:
        """Extract text from content (string or array of blocks)."""
        if isinstance(content, str):
            return content.strip()
        elif isinstance(content, list):
            texts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text", "")
                    if text:
                        texts.append(text)
            return " ".join(texts).strip()
        return ""

    async def parse_jsonl_file(self, filepath: Path) -> List[Dict[str, Any]]:
        """Parse JSONL file into list of entry objects."""
        entries = []
        async with aiofiles.open(filepath, 'r', encoding='utf-8', opener=_open_transcript) as f:
            async for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    entries.append(obj)
                except json.JSONDecodeError:
                    continue
        return entries

    async def scan_for_listing(self, filepath: Path) -> Dict[str, Any]:
        """Lightweight scan: extract summary + counts without loading the full file into memory.

        For listing purposes we need: summary text, message count, and tool call count.
        This streams the file line-by-line, counting as it goes, and stops reading
        content blocks once we have the summary (content blocks are the expensive part).
        """
        summary_text = "(no summary)"
        summary_found = False
        total_messages = 0
        total_tool_calls = 0

        async with aiofiles.open(filepath, 'r', encoding='utf-8', opener=_open_transcript) as f:
            async for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                obj_type = obj.get("type")

                # Count messages
                if obj_type in ("user", "assistant"):
                    total_messages += 1

                # Count tool calls in assistant messages
                if obj_type == "assistant":
                    for block in obj.get("message", {}).get("content", []):
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            total_tool_calls += 1

                # Extract summary (first match wins)
                if not summary_found:
                    if obj_type == "summary" and obj.get("summary"):
                        text = obj["summary"]
                        summary_text = text[:197] + "..." if len(text) > 200 else text
                        summary_found = True
                    elif (obj_type == "user" and
                          not obj.get("isMeta") and
                          obj.get("message", {}).get("content")):
                        content = obj["message"]["content"]
                        text = self.extract_text_from_content(content)
                        if text and not text.startswith("<"):
                            summary_text = text[:197] + "..." if len(text) > 200 else text
                            summary_found = True

        return {
            "summary": summary_text,
            "total_messages": total_messages,
            "total_tool_calls": total_tool_calls,
        }

    async def parse_session_to_conversations(self, entries: List[Dict]) -> List[SessionConversation]:
        """Convert JSONL entries to conversation objects."""
        conversations = []
        current_convo = None

        for obj in entries:
            obj_type = obj.get("type")

            if obj_type == "user" and not obj.get("isMeta"):
                # Start new conversation
                if current_convo:
                    conversations.append(current_convo)

                message_data = obj.get("message", {})
                content = message_data.get("content", "")
                user_text = self.extract_text_from_content(content)

                current_convo = {
                    "user_text": user_text[:100] + "..." if len(user_text) > 100 else user_text,
                    "timestamp": obj.get("timestamp", ""),
                    "messages": [self._build_session_message(obj)],
                    "is_continuation": False,
                }

            elif obj_type == "assistant" and current_convo:
                # Add assistant response to current conversation
                current_convo["messages"].append(self._build_session_message(obj))

        if current_convo:
            conversations.append(current_convo)

        return [SessionConversation(**c) for c in conversations]

    def _build_session_message(self, obj: Dict) -> SessionMessage:
        """Build SessionMessage from JSONL entry."""
        message_data = obj.get("message", {})
        content = message_data.get("content", [])

        # Normalize content to list of blocks
        content_blocks = []
        if isinstance(content, str):
            content_blocks = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            content_blocks = content

        # Parse content blocks
        parsed_blocks = []
        for block in content_blocks:
            if isinstance(block, dict):
                parsed_blocks.append(ContentBlock(**block))

        return SessionMessage(
            type=obj.get("type", "user"),
            timestamp=obj.get("timestamp", ""),
            content=parsed_blocks,
            model=message_data.get("model"),
            usage=message_data.get("usage"),
        )

    # === Public API Methods ===

    async def list_projects(self) -> SessionProjectListResponse:
        """List all projects with session counts."""
        projects_map = {}
        total_sessions = 0

        if not self.projects_dir.exists():
            return SessionProjectListResponse(projects=[], total_sessions=0)

        for project_folder in await self._visible_folders():
            jsonl_files = self._transcripts(project_folder)
            if not jsonl_files:
                continue

            session_count = len(jsonl_files)
            most_recent = max(f.stat().st_mtime for f in jsonl_files)

            projects_map[project_folder.name] = SessionProject(
                folder=project_folder.name,
                name=get_project_display_name(project_folder.name),
                session_count=session_count,
                most_recent=datetime.fromtimestamp(most_recent).isoformat(),
            )
            total_sessions += session_count

        projects = sorted(projects_map.values(), key=lambda p: p.most_recent, reverse=True)
        return SessionProjectListResponse(projects=projects, total_sessions=total_sessions)

    async def _scan_summary(self, session_id: str, folder_name: str, jsonl_file: Path, mtime: float,
                            size: int) -> SessionSummary:
        """Summarise one transcript with the lightweight scan (it streams the file, never loads it whole)."""
        scan = await self.scan_for_listing(jsonl_file)
        return SessionSummary(
            id=session_id,
            project_folder=folder_name,
            project_name=get_project_display_name(folder_name),
            summary=scan["summary"],
            modified_at=datetime.fromtimestamp(mtime).isoformat(),
            size_bytes=size,
            total_messages=scan["total_messages"],
            total_tool_calls=scan["total_tool_calls"],
        )

    async def list_sessions(
        self,
        project_folder: Optional[str] = None,
        limit: int = 50,
        sort_by: str = "date",
        sort_order: str = "desc",
    ) -> SessionListResponse:
        """List session summaries with optional project filter.

        Performance: collects file metadata from the filesystem first, sorts and
        limits *before* parsing any JSONL content. Only the files that will appear
        in the result set are parsed (or served from cache).
        """
        if not self.projects_dir.exists():
            return SessionListResponse(sessions=[], total=0)

        # Determine which project folders to scan
        if project_folder is not None:
            folder = await self._visible_folder(project_folder)
            folders = [folder] if folder else []
        else:
            folders = await self._visible_folders()

        # Phase 1: collect lightweight file metadata without parsing content.
        file_entries: List[Dict[str, Any]] = []
        for folder in folders:
            for jsonl_file in self._transcripts(folder):
                info = jsonl_file.stat()
                file_entries.append({
                    "folder": folder.name,
                    "session_id": jsonl_file.stem,
                    "mtime": info.st_mtime,
                    "size": info.st_size,
                })

        total = len(file_entries)

        # Phase 2: sort by filesystem metadata and limit BEFORE parsing.
        reverse = (sort_order == "desc")
        if sort_by == "date":
            file_entries.sort(key=lambda e: e["mtime"], reverse=reverse)
        elif sort_by == "size":
            file_entries.sort(key=lambda e: e["size"], reverse=reverse)

        file_entries = file_entries[:limit]

        # Phase 3: resolve summaries only for the files we'll return.
        sessions = []
        for entry in file_entries:
            session_id = entry["session_id"]
            folder_name = entry["folder"]

            cached = await self.get_cached_summary(session_id, folder_name)
            if cached:
                sessions.append(cached)
                continue

            # Not cached, or no longer visible. Only a new check can tell, and the open refuses a link after it.
            jsonl_file = await self._visible_transcript(folder_name, session_id)
            try:
                if jsonl_file is None:
                    raise FileNotFoundError
                summary = await self._scan_summary(session_id, folder_name, jsonl_file, entry["mtime"], entry["size"])
            except FileNotFoundError:
                total -= 1
                continue

            sessions.append(summary)
            await self.save_to_cache(summary, jsonl_file)

        return SessionListResponse(sessions=sessions, total=total)

    async def get_session_detail(
        self,
        session_id: str,
        project_folder: str,
        page: int = 1,
    ) -> SessionDetailResponse:
        """Get full session detail with pagination."""
        filepath = await self._visible_transcript(project_folder, session_id)

        if filepath is None:
            raise FileNotFoundError(f"Session not found: {session_id}")

        entries = await self.parse_jsonl_file(filepath)
        conversations = await self.parse_session_to_conversations(entries)

        # Pagination
        total_pages = (len(conversations) + self.PROMPTS_PER_PAGE - 1) // self.PROMPTS_PER_PAGE
        start_idx = (page - 1) * self.PROMPTS_PER_PAGE
        end_idx = start_idx + self.PROMPTS_PER_PAGE
        paginated_conversations = conversations[start_idx:end_idx]

        # Calculate stats
        total_messages = sum(1 for e in entries if e.get("type") in ("user", "assistant"))
        total_tool_calls = sum(
            1 for e in entries
            if e.get("type") == "assistant"
            for block in e.get("message", {}).get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
        )

        # Extract models used
        models_used = list(set(
            e.get("message", {}).get("model")
            for e in entries
            if e.get("type") == "assistant" and e.get("message", {}).get("model")
        ))

        detail = SessionDetail(
            id=session_id,
            project_folder=project_folder,
            project_name=get_project_display_name(project_folder),
            conversations=paginated_conversations,
            total_messages=total_messages,
            total_tool_calls=total_tool_calls,
            models_used=models_used,
        )

        return SessionDetailResponse(
            session=detail,
            current_page=page,
            total_pages=total_pages,
            prompts_per_page=self.PROMPTS_PER_PAGE,
        )

    async def get_dashboard_stats(self) -> SessionStatsResponse:
        """Get session statistics for dashboard.

        Performance: queries the cache DB and filesystem metadata directly
        instead of parsing every JSONL file. Falls back to filesystem counts
        when the cache doesn't have full coverage.
        """
        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today_start - timedelta(days=7)

        # Count total sessions from filesystem (fast — no parsing)
        total_sessions = 0
        present: set[tuple[str, str]] = set()  # (folder, session id) under this request's home
        if self.projects_dir.exists():
            for folder in await self._visible_folders():
                files = self._transcripts(folder)
                total_sessions += len(files)
                present.update((folder.name, file.stem) for file in files)

        # Query cache DB for stats (avoids parsing files)
        sessions_today = 0
        sessions_this_week = 0
        total_messages = 0
        project_counts: Dict[str, int] = {}
        most_active = None

        if self.db:
            result = await self.db.execute(select(SessionCache))
            # The cache holds the sessions of every home, one row per session id. Count a row only if it describes
            # the file under the scoped home (#1065). A row built from another home's file, or from this file before
            # it changed, is refreshed from the scoped file first: one streamed scan, as the session list does.
            counted = []  # (modified_at, total_messages, project name) of each session under the scoped home
            for entry in result.scalars().all():
                if (entry.project_folder, entry.session_id) not in present:
                    continue
                path = await self._visible_transcript(entry.project_folder, entry.session_id)
                try:
                    if path is None:
                        raise FileNotFoundError
                    if await self.get_file_hash(path) != entry.file_hash:
                        info = path.stat()
                        summary = await self._scan_summary(entry.session_id, entry.project_folder, path,
                                                           info.st_mtime, info.st_size)
                        await self.save_to_cache(summary, path)
                        # Count what was just scanned from the scoped file. The row is shared by every home, so
                        # another request may replace it any moment after the save: it is never read back here.
                        counted.append((datetime.fromisoformat(summary.modified_at), summary.total_messages,
                                        summary.project_name or summary.project_folder))
                        continue
                except FileNotFoundError:
                    total_sessions -= 1  # it went away, or became a link, since it was listed
                    continue
                except OSError:
                    continue
                counted.append((entry.modified_at, entry.total_messages, entry.project_name or entry.project_folder))

            for modified, messages, name in counted:
                if modified.tzinfo is None:
                    modified = modified.replace(tzinfo=timezone.utc)
                if modified >= today_start:
                    sessions_today += 1
                if modified >= week_start:
                    sessions_this_week += 1
                total_messages += messages or 0
                project_counts[name] = project_counts.get(name, 0) + 1

            if project_counts:
                most_active = max(project_counts.items(), key=lambda x: x[1])[0]

        return SessionStatsResponse(
            total_sessions=total_sessions,
            sessions_today=sessions_today,
            sessions_this_week=sessions_this_week,
            most_active_project=most_active,
            total_messages=total_messages,
        )
