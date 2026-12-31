"""Local observational delivery reads; legacy protected remedies stay separate."""
import asyncio
import re
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import get_db
from app.api.v1.deps import factory_read_visibility, operator_audit_actor, operator_write_context, require_operator
from app.api.v1.read_authority import read_identity, read_team_scope, require_user_or_legacy_operator
from app.config import settings
from app.models import factory_schemas as wire
from app.models.database import Campaign, MailAgentSession
from app.models.repository_test_suites import RepositoryTestSuite, TestDetector
from app.models.schemas import (
    FactoryReviewAcceptanceDeclaration, SetupPreflightRequest, SetupPreflightResponse,
    SetupPreflightCheck,
)
from app.services.github_client import github_client, GithubClientResponseError
from app.services.github_app_auth_service import GithubAppAuthError, github_app_auth_service
from app.services import campaign_ask_service as campaign_asks
from app.services import campaign_chain_service
from app.services import campaign_health_service
from app.services import campaign_page_service
from app.services import campaign_snapshot_service as campaign_snapshots
from app.services import factory_campaign_list_service as campaign_list_service
from app.services import factory_projection_service as projections
from app.services import milestone_state_service
from app.services.dependency_projection import Reader, reader_for
from app.services.principal import Principal
from app.services.ready_list_service import has_ready_label
from app.services.retro_bottleneck_service import CampaignBottleneckResponse
from app.services.shared_read_cache import shared_read_cache
from app.utils.repo_utils import is_primary_github_checkout


class FactoryReadRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError:
                error = projections.FactoryReadError("invalid_filter", 422)
            except projections.FactoryReadError as exc:
                error = exc
            except HTTPException:
                raise
            except Exception:
                # Neither DB exceptions nor failed observations are empty data.
                # Do not serialize private query parameters or diagnostics.
                error = projections.FactoryReadError("projection_failed", 500)
            return JSONResponse(status_code=error.status,
                                content={"detail": {"code": error.code, "message": str(error)}})

        return handle


router = APIRouter(route_class=FactoryReadRoute)


def _github_rate_limited(exc: httpx.HTTPStatusError) -> bool:
    """Recognize GitHub rate limits without treating every 403 as one."""
    response = exc.response
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if response.headers.get("x-ratelimit-remaining") == "0" or response.headers.get("retry-after"):
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    message = body.get("message", "") if isinstance(body, dict) else ""
    message = message.casefold() if isinstance(message, str) else ""
    return "rate limit" in message or "secondary rate" in message


_FRAMEWORK_SIGNALS: tuple[tuple[str, TestDetector], ...] = (
    (r"\bpytest\b", "pytest"), (r"\bunittest\b", "unittest"),
    (r"\bplaywright\b", "playwright"), (r"\b(?:jest|vitest|mocha)\b", "javascript"),
    (r"\b(?:gtest|google[ -]test)\b", "google_test"), (r"\bcatch2\b", "catch2"),
    (r"\bgo test\b", "go"), (r"\bcargo test\b", "rust"),
    (r"\bjunit\b", "junit"), (r"\bxunit\b", "xunit"),
)
_LANGUAGE_SIGNALS: dict[str, TestDetector] = {
    "python": "pytest", "javascript": "javascript", "typescript": "javascript",
    "go": "go", "rust": "rust", "java": "junit",
}
_SOURCE_GLOBS: dict[TestDetector, list[str]] = {
    "pytest": ["**/test_*.py", "**/*_test.py"], "unittest": ["**/test_*.py"],
    "javascript": ["**/*.test.*", "**/*.spec.*"], "playwright": ["**/*.spec.*"],
    "google_test": ["**/*test*.cc", "**/*test*.cpp"], "catch2": ["**/*test*.cpp"],
    "go": ["**/*_test.go"], "rust": ["**/*.rs"], "junit": ["**/*Test.java"],
    "xunit": ["**/*Tests.cs"],
}


def _test_suite_suggestions(
    jobs: list[tuple[str, str]], language: str,
) -> list[RepositoryTestSuite]:
    suggestions: list[RepositoryTestSuite] = []
    observed: set[tuple[str, str]] = set()
    for workflow, job in jobs:
        workflow, job = workflow.strip(), job.strip()
        key = workflow, job
        if key in observed or not (1 <= len(workflow) <= 255 and 1 <= len(job) <= 255):
            continue
        observed.add(key)
        detector = next((
            name for pattern, name in _FRAMEWORK_SIGNALS if re.search(pattern, job, re.IGNORECASE)
        ), None)
        if detector is None and not re.search(r"\b(?:tests?|testing|ctest|specs?|e2e|end.to.end)\b", job, re.IGNORECASE):
            continue
        if detector is None:
            detector = next((
                name for pattern, name in _FRAMEWORK_SIGNALS if re.search(pattern, workflow, re.IGNORECASE)
            ), _LANGUAGE_SIGNALS.get(language.casefold()))
        suggestions.append(RepositoryTestSuite(
            name=job, workflow=workflow, job=job, detector=detector,
            source_globs=_SOURCE_GLOBS.get(detector, []) if detector else [],
        ))
        if len(suggestions) == 12:
            break
    return suggestions


@router.post("/setup-preflight", response_model=SetupPreflightResponse)
async def setup_preflight(
    request: SetupPreflightRequest,
):
    """Observe setup prerequisites. This route never creates or changes records."""
    checked_at = datetime.now(timezone.utc)
    repository_info: dict | None = None

    async def checkout_check() -> SetupPreflightCheck:
        try:
            path = Path(request.repo_path).expanduser()
            if not path.is_dir():
                return SetupPreflightCheck(status="blocked", code="checkout_unavailable")
            matches = await asyncio.wait_for(
                asyncio.to_thread(
                    is_primary_github_checkout,
                    str(path), request.repo_owner, request.repo_name,
                ),
                timeout=8.0,
            )
            if not matches:
                return SetupPreflightCheck(status="blocked", code="checkout_identity_mismatch")
            return SetupPreflightCheck(status="ready", code="checkout_identity_matches")
        except (asyncio.TimeoutError, subprocess.TimeoutExpired):
            # A bounded Git subprocess timeout is a dated safe unknown, not a
            # server failure. Independent checks keep their own results.
            return SetupPreflightCheck(status="unknown", code="checkout_check_timeout")
        except (OSError, ValueError, KeyError):
            return SetupPreflightCheck(status="unknown", code="checkout_check_failed")

    async def repository_check() -> SetupPreflightCheck:
        nonlocal repository_info
        if not settings.github_token:
            return SetupPreflightCheck(status="blocked", code="polling_credential_missing")
        try:
            repository_info = await asyncio.wait_for(
                github_client.get_repository(request.repo_owner, request.repo_name), timeout=5.0
            )
            return SetupPreflightCheck(status="ready", code="repository_readable")
        except asyncio.TimeoutError:
            return SetupPreflightCheck(status="unknown", code="repository_check_timeout")
        except httpx.HTTPStatusError as exc:
            if _github_rate_limited(exc):
                return SetupPreflightCheck(status="unknown", code="github_rate_limited")
            if exc.response.status_code in (403, 404):
                return SetupPreflightCheck(status="blocked", code="repository_not_readable")
            return SetupPreflightCheck(status="unknown", code="repository_check_failed")
        except Exception:
            return SetupPreflightCheck(status="unknown", code="repository_check_failed")

    async def base_branch_check() -> SetupPreflightCheck:
        if request.base_ref == "origin/HEAD":
            default_branch = repository_info.get("default_branch") if repository_info else None
            if isinstance(default_branch, str) and default_branch.strip():
                return SetupPreflightCheck(status="ready", code="repository_default_branch_available")
            return SetupPreflightCheck(status="unknown", code="repository_default_branch_unknown")
        if not request.base_ref.startswith("origin/"):
            return SetupPreflightCheck(status="blocked", code="base_branch_invalid")
        branch = request.base_ref.removeprefix("origin/")
        try:
            valid = await asyncio.wait_for(asyncio.to_thread(
                subprocess.run,
                ["git", "check-ref-format", f"refs/remotes/{branch}"],
                capture_output=True, text=True, timeout=2, check=False,
            ), timeout=3.0)
        except asyncio.TimeoutError:
            return SetupPreflightCheck(status="unknown", code="base_branch_check_timeout")
        except (OSError, subprocess.TimeoutExpired):
            return SetupPreflightCheck(status="unknown", code="base_branch_check_failed")
        if valid.returncode != 0:
            return SetupPreflightCheck(status="blocked", code="base_branch_invalid")
        try:
            ref = await asyncio.wait_for(
                github_client.get_ref(
                    request.repo_owner, request.repo_name, branch,
                    token=settings.github_token,
                ),
                timeout=5.0,
            )
            return SetupPreflightCheck(
                status="ready" if ref is not None else "blocked",
                code="base_branch_exists" if ref is not None else "base_branch_missing",
            )
        except asyncio.TimeoutError:
            return SetupPreflightCheck(status="unknown", code="base_branch_check_timeout")
        except httpx.HTTPStatusError as exc:
            if _github_rate_limited(exc):
                return SetupPreflightCheck(status="unknown", code="github_rate_limited")
            if exc.response.status_code in (403, 404):
                return SetupPreflightCheck(status="blocked", code="base_branch_not_readable")
            return SetupPreflightCheck(status="unknown", code="base_branch_check_failed")
        except Exception:
            return SetupPreflightCheck(status="unknown", code="base_branch_check_failed")

    async def labels_check() -> tuple[SetupPreflightCheck, SetupPreflightCheck]:
        try:
            labels = await asyncio.wait_for(
                github_client.list_repo_labels(request.repo_owner, request.repo_name), timeout=5.0
            )
        except asyncio.TimeoutError:
            unknown = SetupPreflightCheck(status="unknown", code="label_check_timeout")
            return unknown, unknown
        except httpx.HTTPStatusError as exc:
            if _github_rate_limited(exc):
                unknown = SetupPreflightCheck(status="unknown", code="github_rate_limited")
                return unknown, unknown
            if exc.response.status_code in (403, 404):
                blocked = SetupPreflightCheck(status="blocked", code="labels_not_readable")
                return blocked, blocked
            unknown = SetupPreflightCheck(status="unknown", code="label_check_failed")
            return unknown, unknown
        except GithubClientResponseError:
            # Bounded or unsafe pagination is an incomplete observation, not a block.
            unknown = SetupPreflightCheck(status="unknown", code="label_check_incomplete")
            return unknown, unknown
        except Exception:
            unknown = SetupPreflightCheck(status="unknown", code="label_check_failed")
            return unknown, unknown
        return tuple(
            SetupPreflightCheck(
                status="ready" if found else "blocked",
                code="selected_label_exists" if found else "selected_label_missing",
            )
            for found in (has_ready_label(labels, request.dispatch_label), request.design_label in labels)
        )

    def observed_branch() -> str | None:
        branch = (repository_info.get("default_branch") if request.base_ref == "origin/HEAD"
                  else request.base_ref.removeprefix("origin/"))
        return branch if isinstance(branch, str) and branch else None

    async def checks_read_check() -> SetupPreflightCheck:
        # #3499: a fine-grained token cannot read the check runs of a private repository, and then nothing can merge.
        # The merge gate reads them with the polling credential, also with App authentication.
        if repository_status.status != "ready" or checks["base_branch"].status != "ready":
            return SetupPreflightCheck(status="unknown", code="checks_not_observed")
        try:
            await asyncio.wait_for(github_client.probe_check_runs(
                request.repo_owner, request.repo_name, observed_branch(), token=settings.github_token,
            ), timeout=5.0)
        except asyncio.TimeoutError:
            return SetupPreflightCheck(status="unknown", code="checks_read_timeout")
        except httpx.HTTPStatusError as exc:
            if _github_rate_limited(exc):
                return SetupPreflightCheck(status="unknown", code="github_rate_limited")
            if exc.response.status_code in (403, 404):
                return SetupPreflightCheck(status="blocked", code="checks_not_readable")
            return SetupPreflightCheck(status="unknown", code="checks_read_failed")
        except Exception:
            return SetupPreflightCheck(status="unknown", code="checks_read_failed")
        return SetupPreflightCheck(status="ready", code="checks_readable")

    if request.dispatch_auth_mode == "token":
        dispatch_auth = SetupPreflightCheck(
            status="ready" if settings.github_token else "blocked",
            code="dispatch_token_configured" if settings.github_token else "dispatch_token_missing",
        )
    else:
        try:
            github_app_auth_service.require_configuration(require_bot_login=True)
            installation_id = await asyncio.wait_for(
                github_app_auth_service.resolve_installation(request.repo_owner, request.repo_name),
                timeout=5.0,
            )
            dispatch_auth = SetupPreflightCheck(
                status="ready" if installation_id is not None else "blocked",
                code="github_app_installation_available" if installation_id is not None else "github_app_installation_missing",
            )
        except asyncio.TimeoutError:
            dispatch_auth = SetupPreflightCheck(status="unknown", code="github_app_installation_lookup_timeout")
        except GithubAppAuthError as exc:
            dispatch_auth = SetupPreflightCheck(
                status="blocked" if exc.code == "app_auth_unconfigured" else "unknown",
                code="github_app_configuration_missing" if exc.code == "app_auth_unconfigured" else "github_app_installation_lookup_failed",
            )

    repository_status = await repository_check()
    dispatch_label_status, design_label_status = await labels_check()
    if dispatch_label_status.status == "unknown" or design_label_status.status == "unknown":
        labels_status = SetupPreflightCheck(status="unknown", code="label_check_incomplete")
    elif dispatch_label_status.status == "blocked" or design_label_status.status == "blocked":
        labels_status = SetupPreflightCheck(status="blocked", code="selected_labels_missing")
    else:
        labels_status = SetupPreflightCheck(status="ready", code="selected_labels_exist")
    checks = {
        "checkout_identity": await checkout_check(),
        "polling_credential": SetupPreflightCheck(
            status="ready" if settings.github_token else "blocked",
            code="polling_credential_configured" if settings.github_token else "polling_credential_missing",
        ),
        "operator_credential": SetupPreflightCheck(
            status="ready",
            code="operator_token_configured" if settings.operator_token else "operator_token_not_required",
        ),
        "repository_read": repository_status,
        "labels": labels_status,
        "dispatch_label": dispatch_label_status,
        "design_label": design_label_status,
        "base_branch": await base_branch_check(),
        "dispatch_auth": dispatch_auth,
    }
    checks["checks_read"] = await checks_read_check()
    if all(check.status == "ready" for check in checks.values()):
        status = "ready"
    elif any(check.status == "blocked" for check in checks.values()):
        status = "blocked"
    else:
        status = "unknown"
    remedies = {
        "checkout_unavailable": "Select an available primary checkout, then run this check again.",
        "checkout_identity_mismatch": "Select a primary checkout whose origin matches this repository.",
        "polling_credential_missing": "Configure the operator's GitHub polling credential before activation.",
        "repository_not_readable": "Grant repository read access to the configured GitHub credential.",
        "github_rate_limited": "Wait for GitHub's rate limit to reset, then run this check again.",
        "selected_label_missing": "Create the selected label on the repository, then run this check again.",
        "base_branch_invalid": "Use origin/HEAD or an existing origin/<branch> reference.",
        "base_branch_missing": "Select an existing remote branch or restore the configured branch.",
        "github_app_configuration_missing": "Configure the GitHub App and its bot login before using App authentication.",
        "github_app_installation_missing": "Install the configured GitHub App on this repository.",
        "dispatch_token_missing": "Configure the dispatch GitHub token or select a configured GitHub App.",
        "checks_not_readable": (
            "The GitHub token cannot read the checks of this private repository. Fine-grained tokens cannot do this. "
            "Use a classic token with the `repo` scope, if possible from an account that can reach only the factory's "
            "repositories."),
        "checks_not_observed": "Resolve the repository and base branch checks, then run this check again.",
    }
    for name, check in list(checks.items()):
        if check.status == "ready":
            remedy = "No action is required for this check."
        elif check.status == "unknown":
            # Unknown checks use a specific safe remedy when one exists.
            remedy = remedies.get(check.code, "Keep setup disabled and retry this observation after the service responds.")
        else:
            remedy = remedies.get(check.code, "Review this check's safe code and complete the required host setup.")
        checks[name] = check.model_copy(update={"remedy": remedy})
    # Allowlisted key names with boolean presence only; never values or paths.
    configuration_presence = {
        "github_token": bool(settings.github_token),
        "operator_token": bool(settings.operator_token),
        "github_app_id": bool(settings.github_app_id),
        "github_app_private_key_path": bool(settings.github_app_private_key_path),
        "github_app_bot_login": bool(settings.github_app_bot_login),
    }
    in_file = "in the backend environment file (see the Installation guide, Configuration section)."
    app_step = "Configure the existing GitHub App settings only when App authentication is selected."
    harness_step = "Install the required harness and Agent Mail integration for team activation."
    restart_step = "Apply the documented backend restart when settings change, then repeat this check."
    labels_step = "Create missing labels on GitHub, then repeat this check."
    if checks["operator_credential"].code != "operator_token_not_required":
        host_guidance = [f"Configure github_token and operator_token {in_file}", app_step, harness_step, restart_step,
                         labels_step]
    else:
        # #3195: sign-in is required and there is no key. List only what is still to do, and never the key.
        settings_steps = [step for name, step in (("polling_credential", f"Configure github_token {in_file}"),
                                                  ("dispatch_auth", app_step)) if checks[name].status != "ready"]
        host_guidance = [*settings_steps, harness_step, *([restart_step] if settings_steps else []),
                         *([labels_step] if checks["labels"].status != "ready" else [])]
    suggestions: list[RepositoryTestSuite] = []
    if request.include_suite_suggestions and repository_info and checks["base_branch"].status == "ready":
        branch = observed_branch()
        if branch:
            try:
                jobs = await asyncio.wait_for(
                    github_client.sample_workflow_jobs(request.repo_owner, request.repo_name, branch),
                    timeout=4.0,
                )
            except (TimeoutError, httpx.HTTPError, GithubClientResponseError):
                jobs = []
            language = repository_info.get("language")
            suggestions = _test_suite_suggestions(jobs, language if isinstance(language, str) else "")
    return SetupPreflightResponse(
        status=status,
        observed_at=checked_at,
        checked_at=checked_at,
        checks=checks,
        configuration_presence=configuration_presence,
        host_guidance=host_guidance,
        test_suite_suggestions=suggestions,
    )


@asynccontextmanager
async def _read_snapshot(db: AsyncSession):
    # sqlite3's legacy mode does not begin on SELECT. Establish a real read
    # snapshot before counts/records/authority reads; never acquire a writer.
    if db.get_bind().dialect.name == "sqlite" and not db.in_transaction():
        await db.execute(text("BEGIN"))
    with db.no_autoflush:
        yield db


async def read_snapshot(db: AsyncSession = Depends(get_db)):
    async with _read_snapshot(db):
        yield db


def filters(
    team_id: int | None = Query(None, ge=1, le=2**63 - 1),
    scope_id: int | None = Query(None, ge=1, le=2**63 - 1),
    provider: str | None = Query(None),
):
    return wire.FactoryFilters(team_id=team_id, scope_id=scope_id, provider=provider)


def work_filters(
    selected: wire.FactoryFilters = Depends(filters),
    campaign_id: int | None = Query(None, ge=1, le=2**63 - 1),
    category: str = Query("all", pattern="^(all|open|queued|active|review|attention|split|waiting|deferred|finished|unknown)$"),
    owner_slot_id: int | None = Query(None, ge=1, le=2**63 - 1),
    issue_number: int | None = Query(None, ge=1, le=2**63 - 1),
    sort: str = Query("updated", pattern="^(updated|status|priority)$"),
    dependency: bool = Query(False),
):
    return wire.WorkFilters(**selected.model_dump(), campaign_id=campaign_id, category=category, owner_slot_id=owner_slot_id,
                            issue_number=issue_number, sort=sort, dependency=dependency)


async def _shared_projection(request, db, visibility, query, model, load, *, retain=None):
    async def load_snapshot():
        # Cache hits, denied requests and single-flight waiters do not hold a
        # read transaction. The producer owns its snapshot after admission.
        sessions = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
        async with sessions() as snapshot, _read_snapshot(snapshot):
            return await load(snapshot)

    return await shared_read_cache.response(
        database=db.get_bind(), visibility=visibility, query=query,
        condition=",".join(request.headers.getlist("if-none-match")), model=model, load=load_snapshot, retain=retain,
        remote_address=request.client.host if request.client else "",
    )


async def _dependency_reader(request: Request, db: AsyncSession, visibility: tuple) -> Reader:
    """Whose issues the caller may see now. The cache key and the answer both use this one object.

    So a caller who lost a repository gets another key at once, and never the answer from before. Its session ends
    here: a cache hit and a waiting request hold no transaction.
    """
    principal = read_identity(request)
    if principal is None:  # sign-in is off: only a credential that the visibility check has verified counts
        if visibility[0] == "operator":
            principal = "emergency_key"
        elif visibility[0] == "member":
            principal = MailAgentSession(team_preset_id=visibility[3])
    async with async_sessionmaker(db.bind)() as session:
        return await reader_for(session, principal)


@router.get("/overview", response_model=wire.OverviewResponse)
async def overview(request: Request, selected: wire.FactoryFilters = Depends(filters), db=Depends(get_db),
                   visibility: tuple = Depends(factory_read_visibility)):
    return await _shared_projection(request, db, visibility, ("overview", *selected.model_dump().values()),
                                    wire.OverviewResponse, lambda snapshot: projections.overview(snapshot, selected))


@router.get("/work-items", response_model=wire.WorkListResponse)
async def work_items(
    request: Request,
    selected: wire.WorkFilters = Depends(work_filters),
    limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None),
    db=Depends(get_db), visibility: tuple = Depends(factory_read_visibility),
):
    # Key by field name: model_dump() omits unset optional filters, so positional values alone would
    # give owner_slot_id=N and issue_number=N the same shared-read key.
    reader = await _dependency_reader(request, db, visibility)
    query = ("work-list", tuple(selected.model_dump().items()), limit, cursor, reader.key)
    team_ids = read_team_scope(request)
    return await _shared_projection(
        request, db, visibility, query, wire.WorkListResponse,
        lambda snapshot: projections.work_list(snapshot, selected, limit, cursor, team_ids, reader))


@router.get("/work-items/{item_id}", response_model=wire.WorkDetailResponse)
async def work_item(item_id: int, request: Request, db=Depends(get_db),
                    visibility: tuple = Depends(factory_read_visibility)):
    if not 0 < item_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    reader = await _dependency_reader(request, db, visibility)
    return await _shared_projection(request, db, visibility, ("work-detail", item_id, reader.key), wire.WorkDetailResponse,
                                    lambda snapshot: projections.work_detail(snapshot, item_id, reader))


@router.get("/milestone-states", response_model=wire.MilestoneStatesResponse)
async def milestone_states(
    team_id: int | None = Query(None, ge=1, le=2**63 - 1),
    scope_id: int | None = Query(None, ge=1, le=2**63 - 1),
    db=Depends(read_snapshot),
):
    selected = wire.FactoryFilters(team_id=team_id, scope_id=scope_id)
    await projections.validate_filters(db, selected)
    return await milestone_state_service.milestone_states(db, selected)


@router.get("/repositories", response_model=wire.RepositoryListResponse)
async def repositories(
    selected: wire.FactoryFilters = Depends(filters),
    limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None),
    db=Depends(read_snapshot),
):
    return await projections.repositories(db, selected, limit, cursor)


@router.get("/campaigns", response_model=campaign_list_service.CampaignListResponse)
async def campaigns(
    request: Request,
    selected: wire.FactoryFilters = Depends(filters),
    status: str = Query("all"),
    limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None),
    db=Depends(get_db), visibility: tuple = Depends(factory_read_visibility),
):
    """#1252: the campaigns list. It reads the database and the snapshot cache only, never GitHub."""
    async def load(snapshot):
        await projections.validate_filters(snapshot, selected)
        return await campaign_list_service.campaign_list(
            snapshot, team_id=selected.team_id, scope_id=selected.scope_id, status=status, limit=limit, cursor=cursor,
            team_ids=team_ids)

    team_ids = read_team_scope(request)

    try:
        offset = int(cursor) if cursor else 0
    except ValueError:
        raise projections.FactoryReadError("invalid_filter", 422) from None
    query = ("campaign-list", *selected.model_dump().values(), status, limit, offset)
    return await _shared_projection(request, db, visibility, query, campaign_list_service.CampaignListResponse, load)


@router.get("/campaigns/{campaign_id}/bottlenecks", response_model=CampaignBottleneckResponse)
async def campaign_bottlenecks(
    campaign_id: int,
    previous_top: str | None = Query(None, pattern=r"^(?:[a-f0-9]{64})?$"),
    db=Depends(read_snapshot),
):
    if not 0 < campaign_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None:
        raise projections.FactoryReadError("resource_not_found", 404)
    return await campaign_page_service.read_bottlenecks(db, campaign, github_client, previous_top=previous_top)


@router.get("/campaigns/{campaign_id}/health", response_model=campaign_health_service.CampaignHealthResponse)
async def campaign_health(campaign_id: int, request: Request, db=Depends(get_db),
                          visibility: tuple = Depends(factory_read_visibility)):
    """#1256: item time, cost and the last-four-hours bottleneck for the Overview health block. Read only."""
    if not 0 < campaign_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    async def load(snapshot):
        campaign = await snapshot.get(Campaign, campaign_id)
        if campaign is None:
            raise projections.FactoryReadError("resource_not_found", 404)
        return await campaign_health_service.campaign_health(snapshot, campaign, github_client)

    return await _shared_projection(
        request, db, visibility, ("campaign-health", campaign_id), campaign_health_service.CampaignHealthResponse,
        load, retain=lambda result: result.source != "building",
    )


@router.get("/campaigns/{campaign_id}/snapshot", response_model=campaign_page_service.CampaignPageResponse)
async def campaign_snapshot(
    campaign_id: int,
    repository: str | None = Query(None, min_length=3, max_length=campaign_page_service.REPOSITORY_MAX,
                                   pattern=campaign_page_service.REPOSITORY_PATTERN),
    db=Depends(read_snapshot),
):
    """#1253: the campaign header and its full snapshot for the live campaign page. Read only.

    #1254: ``repository`` (owner/name) restricts every member-based section to that repository of the campaign."""
    if not 0 < campaign_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None:
        raise projections.FactoryReadError("resource_not_found", 404)
    try:
        return await campaign_page_service.campaign_page(db, campaign, github_client, repository)
    except campaign_snapshots.RepositoryNotInCampaign:
        raise HTTPException(status_code=404, detail="repository_not_in_campaign") from None


@router.get("/campaigns/{campaign_id}/chain", response_model=wire.CampaignChainResponse)
async def campaign_chain(
    campaign_id: int, request: Request, scope_id: int | None = Query(None, ge=1, le=2**63 - 1),
    db=Depends(get_db), visibility: tuple = Depends(factory_read_visibility),
):
    """#3123: what waits for what in a campaign. It reads the database only, once for all readers."""
    if not 0 < campaign_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    reader = await _dependency_reader(request, db, visibility)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False, autoflush=False)
    # Before the cache: a cached reading must not answer for a retired team or a scope that has moved away.
    async with sessions() as snapshot, _read_snapshot(snapshot):
        _, scopes = await campaign_chain_service.chain_scopes(snapshot, campaign_id, scope_id)
        query = ("campaign-chain", campaign_id, scope_id, tuple(scope.id for scope in scopes))

    async def load():
        async with sessions() as snapshot, _read_snapshot(snapshot):
            reading = await campaign_chain_service.read_chain(snapshot, campaign_id, scope_id)
            return reading, datetime.now(timezone.utc)

    reading, generated_at = await shared_read_cache.value(
        database=db.get_bind(), visibility=visibility, query=query, load=load,
        remote_address=request.client.host if request.client else "")
    # The cached reading is for nobody: only this reader's view of it leaves the route.
    return campaign_chain_service.chain_response(reading, generated_at, reader)


@router.get("/campaigns/{campaign_id}/snapshot/versions/{version_id}", response_model=campaign_asks.PinnedCampaignSnapshot)
async def campaign_pinned_snapshot(campaign_id: int, version_id: int, db: AsyncSession = Depends(read_snapshot)):
    """Return the stored snapshot identified by an ask's referenced_version_id."""
    if not (0 < campaign_id < 2**63 and 0 < version_id < 2**63):
        raise projections.FactoryReadError("invalid_filter", 422)
    if await db.get(Campaign, campaign_id) is None:
        raise projections.FactoryReadError("resource_not_found", 404)
    try:
        return await campaign_asks.read_pinned_snapshot(db, campaign_id, version_id)
    except campaign_asks.AskError as error:
        status = 404 if error.code == "campaign_ask_pin_not_found" else 409
        raise HTTPException(status_code=status, detail={"code": error.code, "message": error.detail}) from None


@router.get("/repositories/{scope_id}", response_model=wire.RepositoryDetailResponse)
async def repository(scope_id: int, db=Depends(read_snapshot)):
    if not 0 < scope_id < 2**63:
        raise projections.FactoryReadError("invalid_filter", 422)
    return await projections.repository_detail(db, scope_id)


# ---------------------------------------------------------------------------
# P05: observation ledger reads and safe delivery metrics
# ---------------------------------------------------------------------------

@router.get("/audit-events")
async def list_factory_audit_events(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    event_kind: str | None = None,
    team_context_key: str | None = None,
    scope_context_key: str | None = None,
    item_context_key: str | None = None,
    team_id: int | None = None,
    scope_id: int | None = None,
    item_id: int | None = None,
    occurred_after: datetime | None = None,
    occurred_before: datetime | None = None,
    identity=Depends(require_user_or_legacy_operator),
    db=Depends(get_db),
):
    """A15/A16/A21/A38: paginated audit reads with member team filtering.

    ``occurred_after`` and ``occurred_before`` bound the event time (#516). A
    time without a zone is UTC. Without them the read is unchanged.

    Historical context keys address retained history after deletion; current
    ID filters resolve the current resource context key. Agent tokens do not
    authorize audit reads. Deleted live links are labelled unavailable while
    snapshot labels remain readable.
    """
    from sqlalchemy import func, select

    from app.models.database import FactoryAuditEvent
    from app.models.schemas import FactoryAuditEventPage, FactoryAuditEventRead
    from app.services.factory_audit_service import current_context_key as _current_key

    if isinstance(identity, Principal) and identity.role == "member":
        # An empty explicit key must not suppress resolution of a numeric team.
        team_context_key = (team_context_key or "").strip() or None
        if team_id is None and team_context_key is None:
            raise HTTPException(403, detail={"code": "admin_required"})

    # C05/R01: current-ID filters resolve the active key of the current
    # resource lifetime. The read never allocates a key and performs no write.
    # A current ID with no recorded lifetime key selects no events.
    unresolved = False
    for numeric, kind, supplied in (
        (team_id, "team", team_context_key),
        (scope_id, "scope", scope_context_key),
        (item_id, "item", item_context_key),
    ):
        if numeric is None or supplied is not None:
            continue
        resolved = await _current_key(db, kind, numeric)
        if resolved is None:
            unresolved = True
        elif kind == "team":
            team_context_key = resolved
        elif kind == "scope":
            scope_context_key = resolved
        else:
            item_context_key = resolved
    if unresolved:
        return FactoryAuditEventPage(
            items=[], total=0, page=page, page_size=page_size,
            team_context_key=team_context_key, scope_context_key=scope_context_key,
            event_kind=event_kind, snapshot_labels=[])

    stmt = select(FactoryAuditEvent)
    count_stmt = select(func.count()).select_from(FactoryAuditEvent)
    if occurred_after is not None:
        after = _naive_utc(occurred_after)
        stmt = stmt.where(FactoryAuditEvent.occurred_at >= after)
        count_stmt = count_stmt.where(FactoryAuditEvent.occurred_at >= after)
    if occurred_before is not None:
        before = _naive_utc(occurred_before)
        stmt = stmt.where(FactoryAuditEvent.occurred_at <= before)
        count_stmt = count_stmt.where(FactoryAuditEvent.occurred_at <= before)
    if event_kind:
        stmt = stmt.where(FactoryAuditEvent.event_kind == event_kind)
        count_stmt = count_stmt.where(FactoryAuditEvent.event_kind == event_kind)
    if team_context_key:
        stmt = stmt.where(FactoryAuditEvent.team_context_key == team_context_key)
        count_stmt = count_stmt.where(FactoryAuditEvent.team_context_key == team_context_key)
    if scope_context_key:
        stmt = stmt.where(FactoryAuditEvent.scope_context_key == scope_context_key)
        count_stmt = count_stmt.where(FactoryAuditEvent.scope_context_key == scope_context_key)
    if item_context_key:
        stmt = stmt.where(FactoryAuditEvent.item_context_key == item_context_key)
        count_stmt = count_stmt.where(FactoryAuditEvent.item_context_key == item_context_key)
    total = int((await db.execute(count_stmt)).scalar_one_or_none() or 0)
    rows = (await db.execute(
        stmt.order_by(FactoryAuditEvent.occurred_at.desc(), FactoryAuditEvent.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    items = []
    labels: set[str] = set()
    for row in rows:
        if row.context_snapshot:
            labels.update(str(key) for key in row.context_snapshot.keys())
        items.append(FactoryAuditEventRead(
            id=row.id, occurred_at=row.occurred_at, recorded_at=row.recorded_at,
            event_kind=row.event_kind, source=row.source, record_kind=row.record_kind,
            fact_source=row.fact_source, fact_time=row.fact_time,
            actor_kind=row.actor_kind, actor_reference=row.actor_reference,
            actor_credential=row.actor_credential,
            team_preset_id=row.team_preset_id, team_slot_id=row.team_slot_id,
            scope_id=row.scope_id, item_id=row.item_id, revision_id=row.revision_id,
            request_id=row.request_id,
            team_context_key=row.team_context_key, scope_context_key=row.scope_context_key,
            item_context_key=row.item_context_key, context_snapshot=row.context_snapshot,
            correlation_id=row.correlation_id, sanitized_reason=row.sanitized_reason,
            before_values=row.before_values, after_values=row.after_values,
            action_outcome=row.action_outcome, delivery_outcome=row.delivery_outcome,
            completion_kind=row.completion_kind, human_review_evidence=row.human_review_evidence,
            live_links_available=any(value is not None for value in (
                row.team_preset_id, row.scope_id, row.item_id, row.revision_id)),
        ))
    return FactoryAuditEventPage(
        items=items, total=total, page=page, page_size=page_size,
        team_context_key=team_context_key, scope_context_key=scope_context_key,
        event_kind=event_kind, snapshot_labels=sorted(labels))


def _naive_utc(value: datetime) -> datetime:
    """The ledger stores UTC without a zone. A time without a zone is UTC."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class ContextKeyEntry(BaseModel):
    """One team or repository that the ledger can filter by (#516)."""

    # None: the live resource has no recorded event yet, so it has no key.
    context_key: str | None
    display_name: str
    retired_at: datetime | None = None
    event_count: int = 0
    current: bool


class ContextKeyList(BaseModel):
    teams: list[ContextKeyEntry]
    repositories: list[ContextKeyEntry]


@router.get("/context-keys", response_model=ContextKeyList)
async def list_factory_context_keys(
    _operator: None = Depends(require_operator),
    db=Depends(get_db),
):
    """#516: the teams and repositories that the Audit filters can choose.

    One entry for each context key, current or retired, with the live name
    for a current key and the last stored name for a retired one. A live team
    or repository with no recorded event has no key yet; it is listed with
    ``context_key`` null. The read allocates no key and writes nothing.
    A renamed team keeps its key, so it is one entry under its current name.
    """
    from sqlalchemy import func, select

    from app.models.database import (
        AgentTeamPreset, FactoryAuditEvent, FactoryContextKey, TeamGithubScope,
    )

    async def build(key_kind: str, key_column, label_of, live: dict[int, str], fallback: str):
        keys = (await db.execute(
            select(FactoryContextKey).where(FactoryContextKey.key_kind == key_kind)
        )).scalars().all()
        counts = dict((await db.execute(
            select(key_column, func.count()).where(key_column.is_not(None)).group_by(key_column)
        )).all())
        entries: list[ContextKeyEntry] = []
        keyed_ids: set[int] = set()
        for key in keys:
            if key.retired_at is None and key.numeric_id in live:
                keyed_ids.add(key.numeric_id)
                name, current = live[key.numeric_id], True
            else:
                newest = (await db.execute(
                    select(FactoryAuditEvent.context_snapshot)
                    .where(key_column == key.context_key)
                    .order_by(FactoryAuditEvent.occurred_at.desc(), FactoryAuditEvent.id.desc())
                    .limit(1)
                )).scalar_one_or_none()
                name, current = label_of(newest or {}) or fallback, False
            entries.append(ContextKeyEntry(
                context_key=key.context_key, display_name=name,
                retired_at=None if current else (key.retired_at or key.created_at),
                event_count=int(counts.get(key.context_key, 0)), current=current))
        for numeric_id, name in live.items():
            if numeric_id not in keyed_ids:
                entries.append(ContextKeyEntry(
                    context_key=None, display_name=name, event_count=0, current=True))
        return entries

    def team_label(snapshot: dict) -> str | None:
        name = snapshot.get("team_display_name")
        return name if isinstance(name, str) and name else None

    def scope_label(snapshot: dict) -> str | None:
        repo = snapshot.get("repo_name")
        if not isinstance(repo, str) or not repo:
            return None
        owner = snapshot.get("repo_owner")
        return f"{owner}/{repo}" if isinstance(owner, str) and owner else repo

    teams = {row.id: row.name for row in (await db.execute(select(AgentTeamPreset))).scalars().all()}
    scopes = {
        row.id: f"{row.repo_owner}/{row.repo_name}"
        for row in (await db.execute(select(TeamGithubScope))).scalars().all()
    }
    return ContextKeyList(
        teams=await build("team", FactoryAuditEvent.team_context_key, team_label, teams, "Unnamed team"),
        repositories=await build(
            "scope", FactoryAuditEvent.scope_context_key, scope_label, scopes, "Unnamed repository"),
    )


@router.post("/review-acceptances", status_code=201)
async def declare_review_acceptance(
    declaration: FactoryReviewAcceptanceDeclaration,
    db=Depends(get_db),
    write_context: dict | None = Depends(operator_write_context),
):
    """A32: record one trusted review acceptance declaration.

    Operator-protected and observational. The operator credential
    authenticates the recording action only; the declared reviewer stays a
    separate field. The route never changes work state, approvals, merges,
    retries, leases or counters. A binding refusal or replay conflict is
    recorded as one rejected observation and returns 409.
    """
    from app.models.schemas import FactoryReviewAcceptanceRead
    from app.services import factory_audit_service as audit

    operation_id = f"review_acceptance:{declaration.declaration_id}"
    recording_actor = operator_audit_actor(write_context)
    replay = (await db.execute(text(
        "SELECT id FROM factory_audit_events WHERE operation_id = :op"
        " AND event_kind = 'review_acceptance_declared' LIMIT 1"),
        {"op": operation_id})).first()
    try:
        event, counted, delivered = await audit.record_review_acceptance(
            db, declaration, recording_actor=recording_actor)
        await db.commit()
    except (audit.ReviewDeclarationRefused, audit.ReplayConflictError) as exc:
        refusal = exc.code if isinstance(exc, audit.ReviewDeclarationRefused) else "replay_conflict"
        await db.rollback()
        await audit.record_observation(
            db, event_kind="review_acceptance_declared", source="operator_declaration",
            occurred_at=datetime.utcnow(), actor=recording_actor,
            action_outcome="rejected",
            item_id=None if refusal == "work_item_not_found" else declaration.work_item_id,
            correlation_id=operation_id, sanitized_reason=f"declaration refused: {refusal}")
        return JSONResponse(status_code=409, content=FactoryReviewAcceptanceRead(
            operation_id=operation_id, refusal=refusal).model_dump())
    body = FactoryReviewAcceptanceRead(
        event_id=event.id, operation_id=operation_id, counted=counted,
        delivery_established=delivered)
    if replay is not None:
        return JSONResponse(status_code=200, content=body.model_dump())
    return body


@router.get("/metrics")
async def get_factory_metrics(
    window_start: datetime,
    window_end: datetime,
    filter_scope: str = "all",
    team_context_key: str | None = None,
    scope_context_key: str | None = None,
    db=Depends(get_db),
):
    """A23-A38: safe aggregates with window, scope, unit, samples and
    coverage. Ordinary factory read: no protected details, no fresh GitHub
    fetches and no writes.
    """
    from app.services import factory_metrics_service as _metrics
    return await _metrics.build_metrics_window(
        db,
        window_start=window_start,
        window_end=window_end,
        filter_scope=filter_scope,
        team_context_key=team_context_key,
        scope_context_key=scope_context_key,
    )
