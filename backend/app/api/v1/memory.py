"""API endpoints for memory management (CLAUDE.md, rules, etc.)."""
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import registered_project, registered_project_paths, require_operator_for_file_access
from app.database import get_db
from app.services.memory_service import MemoryService
from app.utils.path_utils import get_user_home
from app.utils.safe_paths import PathNotAllowed, allowed_path, is_secret

router = APIRouter(prefix="/memory", tags=["Memory"])


async def _memory_path(file_path: str, db: AsyncSession) -> str:
    """Codebase audit 2026-11-30, WS-3 CRIT-1: a memory file is a Markdown file in the scope user's ~/.claude, the managed
    policy file, or inside a registered project. Anything else answers 403."""
    try:
        return str(_memory_allowed(file_path, await registered_project_paths(db)))
    except PathNotAllowed:
        raise HTTPException(status_code=403, detail="path_not_allowed") from None


async def _memory_entry(file_path: str, db: AsyncSession) -> str:
    """The entry a delete removes: the file the user chose, never a link's target (#1738 fourth review).

    Its target must be an allowed memory file, and the entry itself must be a Markdown name in a folder inside the
    scope user's ~/.claude or a registered project. The service keeps the managed-policy check.
    """
    projects = await registered_project_paths(db)
    try:
        _memory_allowed(file_path, projects)
        requested = Path(file_path).expanduser()
        if not requested.is_absolute():
            raise PathNotAllowed()
        folder = allowed_path(str(requested.parent), roots=[get_user_home() / ".claude", *projects])
        entry = folder / requested.name
        if entry.suffix.lower() != ".md" or is_secret(entry):
            raise PathNotAllowed()
    except PathNotAllowed:
        raise HTTPException(status_code=403, detail="path_not_allowed") from None
    return str(entry)


def _memory_allowed(file_path: str, projects: List[str]):
    return allowed_path(file_path, files=[MemoryService._get_managed_claude_md()],
                        roots=[get_user_home() / ".claude", *projects], suffixes=(".md",))


# Request/Response schemas
class MemoryFileResponse(BaseModel):
    """Response for a memory file."""

    path: str
    exists: bool
    content: Optional[str] = None
    imports: List[str] = []
    frontmatter: Dict[str, Any] = {}
    error: Optional[str] = None


class MemoryHierarchyItem(BaseModel):
    """Item in the memory hierarchy."""

    path: str
    scope: str
    type: str
    exists: bool
    readonly: bool
    description: str
    name: Optional[str] = None
    relative_path: Optional[str] = None


class MemoryHierarchyResponse(BaseModel):
    """Response for memory hierarchy."""

    files: List[MemoryHierarchyItem]


class RuleInfo(BaseModel):
    """Info about a rule file."""

    name: str
    path: str
    relative_path: str
    frontmatter: Dict[str, Any] = {}
    scoped_paths: List[str] = []
    description: str = ""
    content_preview: str = ""


class RulesListResponse(BaseModel):
    """Response for rules list."""

    rules: List[RuleInfo]
    rules_dir: str


class SaveMemoryRequest(BaseModel):
    """Request to save a memory file."""

    content: str


class SaveMemoryResponse(BaseModel):
    """Response for save operation."""

    success: bool
    path: str
    error: Optional[str] = None


class CreateRuleRequest(BaseModel):
    """Request to create a new rule."""

    name: str
    content: str
    paths: Optional[List[str]] = None
    description: Optional[str] = None


class AutoMemoryFileInfo(BaseModel):
    """Info about an auto-memory file."""

    name: str
    path: str
    size: int
    modified_at: float


class AutoMemoryListResponse(BaseModel):
    """Response for auto-memory file listing."""

    memory_dir: str
    files: List[AutoMemoryFileInfo]


class ImportTreeNode(BaseModel):
    """Node in the import tree."""

    path: str
    exists: bool
    cycle: bool = False
    imports: List["ImportTreeNode"] = []
    error: Optional[str] = None


# Make the self-reference work
ImportTreeNode.model_rebuild()


class ImportTreeResponse(BaseModel):
    """Response for import tree resolution."""

    tree: ImportTreeNode


# Endpoints


@router.get("/hierarchy", response_model=MemoryHierarchyResponse)
async def get_memory_hierarchy(
    project_path: Optional[str] = Depends(registered_project),
):
    """
    Get the memory file hierarchy.

    Returns all memory files (CLAUDE.md, rules) with their locations,
    scopes, and existence status.
    """
    files = MemoryService.get_memory_hierarchy(project_path)
    return MemoryHierarchyResponse(files=files)


@router.get("/file", response_model=MemoryFileResponse, dependencies=[Depends(require_operator_for_file_access)])
async def get_memory_file(
    file_path: str = Query(..., description="Absolute path to the memory file"),
    include_imports: bool = Query(True, description="Extract import references"),
    db: AsyncSession = Depends(get_db),
):
    """
    Get a specific memory file with content and metadata.
    """
    result = MemoryService.get_memory_file(await _memory_path(file_path, db), include_imports)
    return MemoryFileResponse(**result)


@router.put("/file", response_model=SaveMemoryResponse)
async def save_memory_file(
    file_path: str = Query(..., description="Absolute path to the memory file"),
    request: SaveMemoryRequest = ...,
    db: AsyncSession = Depends(get_db),
):
    """
    Save content to a memory file.

    Creates the file and parent directories if they don't exist.
    Cannot modify the managed policy file (/etc/claude-code/CLAUDE.md).
    """
    result = MemoryService.save_memory_file(await _memory_path(file_path, db), request.content)

    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error", "Save failed"))

    return SaveMemoryResponse(**result)


@router.delete("/file", response_model=SaveMemoryResponse)
async def delete_memory_file(
    file_path: str = Query(..., description="Absolute path to the memory file"),
    db: AsyncSession = Depends(get_db),
):
    """
    Delete a memory file.

    Cannot delete the managed policy file.
    """
    result = MemoryService.delete_memory_file(await _memory_entry(file_path, db))

    if not result["success"]:
        raise HTTPException(
            status_code=400, detail=result.get("error", "Delete failed")
        )

    return SaveMemoryResponse(**result)


@router.get("/rules", response_model=RulesListResponse)
async def list_rules(
    project_path: Optional[str] = Depends(registered_project),
):
    """
    List all rules in the .claude/rules/ directory.
    """
    from app.utils.path_utils import get_project_claude_dir

    rules = MemoryService.list_rules(project_path)
    # No project chosen: there is no rules folder to name (not the backend's working directory) (#1068).
    rules_dir = str(get_project_claude_dir(project_path) / "rules") if project_path else ""

    return RulesListResponse(rules=rules, rules_dir=rules_dir)


@router.post("/rules", response_model=SaveMemoryResponse)
async def create_rule(
    project_path: Optional[str] = Depends(registered_project),
    request: CreateRuleRequest = ...,
):
    """
    Create a new rule file in .claude/rules/.
    """
    result = MemoryService.create_rule(
        project_path=project_path,
        name=request.name,
        content=request.content,
        paths=request.paths,
        description=request.description,
    )

    if not result["success"]:
        raise HTTPException(
            status_code=400, detail=result.get("error", "Create failed")
        )

    return SaveMemoryResponse(**result)


@router.get("/auto-memory", response_model=AutoMemoryListResponse)
async def list_auto_memory(
    project_path: Optional[str] = Depends(registered_project),
):
    """
    List auto-memory files for a project.

    Returns .md files from ~/.claude/projects/<encoded-path>/memory/.
    """
    if not project_path:
        raise HTTPException(status_code=422, detail="project_path is required")
    result = MemoryService.list_auto_memory(project_path)
    return AutoMemoryListResponse(**result)


@router.get("/imports", response_model=ImportTreeResponse, dependencies=[Depends(require_operator_for_file_access)])
async def resolve_imports(
    file_path: str = Query(..., description="Path to the memory file"),
    db: AsyncSession = Depends(get_db),
):
    """
    Resolve the import tree for a memory file.

    Returns the full tree of @import references with cycle detection.
    """
    projects = await registered_project_paths(db)
    root = await _memory_path(file_path, db)

    def allow(path):
        try:
            return _memory_allowed(str(path), projects)
        except PathNotAllowed:
            return None

    tree = MemoryService.resolve_imports(root, allow=allow)
    return ImportTreeResponse(tree=ImportTreeNode(**tree))
