"""Safe work observations. These reads grant no execution or recovery authority."""
import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import require_mail_session
from app.database import get_db
from app.models.database import GithubWorkItem, MailAgentSession, TeamGithubScope
from app.models.github_work_progress_schemas import GithubWorkProgressResponse
from app.services.github_check_observation import GithubCheckObservationError
from app.services.github_client import github_client
from app.services.github_coordination_service import CoordinationError, github_coordination_service
from app.services.github_summary_publication_service import SummaryUnavailable, github_summary_publication_service
from app.services.github_work_progress_service import (
    _TERMINAL_REPORT_STATUSES, TerminalSource, github_work_progress_service, read_terminal_source,
)
from mcp_shim.work_remaining_protocol import public_generation

router = APIRouter()
logger = logging.getLogger(__name__)
_PROGRESS_TIMEOUT = 9


async def _progress(item_id: int, response: Response, db: AsyncSession, *,
                    timeout: float = _PROGRESS_TIMEOUT) -> GithubWorkProgressResponse:
    """The full internal result, nonce included. Only an authenticated route may use it and it never returns it."""
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await asyncio.wait_for(github_work_progress_service.summary(db, item_id), timeout=timeout)
    except TimeoutError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="progress_observation_unavailable") from None
    if result is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    return result


def _remaining_context_reason(item_id: int, result: GithubWorkProgressResponse, row: TerminalSource) -> str | None:
    context = result.remaining_work_context
    if context is None:
        return "no_context"
    if result.dispatch_nonce != row.dispatch_nonce:
        return "nonce_changed"
    if result.owner_slot_id != row.owner_slot_id or context.owner_slot_id != row.owner_slot_id:
        return "owner_changed"
    if context.scope_revision != row.active_scope_revision:
        return "revision_changed"
    if context.generation != public_generation(item_id, row.dispatch_nonce or ""):
        return "generation_changed"
    # A terminal context also binds the selected source. Check this before an otherwise retryable status change.
    if result.remaining_work_context_basis in {"recorded_head", "merged_head"} and (
            row.dispatch_status not in _TERMINAL_REPORT_STATUSES or row.leased_workspace_id is not None
            or (row.source_sha, row.basis) != (context.source_sha, result.remaining_work_context_basis)):
        return "terminal_mismatch"
    if result.remaining_work_context_status != row.dispatch_status:
        return "status_changed"
    return None


@router.get("/github-work-items/{item_id}/progress", response_model=GithubWorkProgressResponse)
async def work_progress(item_id: int, response: Response, db: AsyncSession = Depends(get_db)):
    """Unauthenticated: the dispatch is named by its public generation, never by the nonce."""
    result = await _progress(item_id, response, db)
    return result.model_copy(update={"dispatch_nonce": None})


@router.get("/github-work-items/{item_id}/remaining-work-context", response_model=GithubWorkProgressResponse)
async def remaining_work_context(item_id: int, response: Response,
                                principal: MailAgentSession = Depends(require_mail_session),
                                db: AsyncSession = Depends(get_db)):
    """Only the current team Leader prepares the public, advisory report context."""
    response.headers["Cache-Control"] = "no-store"
    principal_id = principal.id
    item = await db.get(GithubWorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="GitHub work item not found")
    scope_id = item.scope_id
    try:
        await github_coordination_service.require_leader(db, scope_id, principal)
        clock = asyncio.get_running_loop().time
        deadline = clock() + _PROGRESS_TIMEOUT
        previous = None
        for _ in range(2):
            result = await _progress(item_id, response, db, timeout=deadline - clock())
            # Observation ends its DB snapshot. Recheck the Leader, then read one joined projection of the item,
            # lease and merge facts. The final comparisons and response are synchronous after that projection.
            current = await db.get(MailAgentSession, principal_id, populate_existing=True)
            if current is None:
                raise HTTPException(status_code=409, detail="progress_context_changed")
            await github_coordination_service.require_leader(db, scope_id, current)
            row = await read_terminal_source(db, item_id)
            if row is None or row.scope_id != scope_id:
                raise HTTPException(status_code=409, detail="progress_context_changed")
            reason = _remaining_context_reason(item_id, result, row)
            if previous is not None and reason in {None, "status_changed"}:
                # The retry must remain bound to the first observation's dispatch, owner, revision and terminal source.
                earlier_reason = _remaining_context_reason(item_id, previous, row)
                if earlier_reason not in {None, "status_changed"}:
                    reason = earlier_reason
            if reason is None:
                return result.model_copy(update={"dispatch_nonce": None})
            if reason != "status_changed":
                break
            previous = result
        logger.warning("Remaining work context refused for work item %s: %s", item_id, reason)
        return JSONResponse(status_code=409, content={"detail": "progress_context_unavailable", "reason": reason},
                            headers={"Cache-Control": "no-store"})
    except CoordinationError as error:
        raise HTTPException(status_code=error.status, detail=error.code) from error


async def _leader_scope(db: AsyncSession, scope_id: int, principal: MailAgentSession) -> TeamGithubScope:
    scope = await db.get(TeamGithubScope, scope_id)
    if scope is None:
        raise HTTPException(status_code=404, detail="scope_not_found")
    try:
        await github_coordination_service.require_leader(db, scope_id, principal)
    except CoordinationError as error:
        raise HTTPException(status_code=error.status, detail=error.code) from error
    return scope


def _checks_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="github_checks_unavailable", headers={"Retry-After": "10"})


@router.get("/github-pull-summaries/{scope_id}/{pull_number}")
async def render_pull_summary(scope_id: int, pull_number: int,
                              principal: MailAgentSession = Depends(require_mail_session),
                              db: AsyncSession = Depends(get_db)):
    """Render the generated review and remaining-work blocks for a pull request. This GET writes nothing."""
    scope = await _leader_scope(db, scope_id, principal)
    try:
        return await github_summary_publication_service.render(db, scope, pull_number, github_client)
    except GithubCheckObservationError:
        raise _checks_unavailable() from None
    except SummaryUnavailable as error:
        raise HTTPException(status_code=502, detail="summary_unavailable") from error


@router.post("/github-pull-summaries/{scope_id}/{pull_number}/publish")
async def publish_pull_summary(scope_id: int, pull_number: int,
                               principal: MailAgentSession = Depends(require_mail_session),
                               db: AsyncSession = Depends(get_db)):
    """The Leader's one mutation: write or refresh the system-owned summary comment. It never edits a body."""
    scope = await _leader_scope(db, scope_id, principal)
    try:
        result = await github_summary_publication_service.publish_pull(db, scope, pull_number, github_client)
    except GithubCheckObservationError:
        raise _checks_unavailable() from None
    return {"result": result, "pull_number": pull_number}
