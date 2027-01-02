"""FastAPI application entry point."""
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from sqlalchemy.exc import OperationalError
from starlette.routing import Route
from mcp_shim.environment_warning import warn_legacy_environment

from app.api.v1.auth_no_store import AuthNoStore
from app.api.v1.mobile_session_authority import MobileSessionAuthority
from app.api.v1.read_authority import (
    API_DOCUMENTATION_PATHS, protect_api_documentation, require_read_authority,
)
from app.api.v1.router import router as api_v1_router
from app.config import RETIRED_SETTINGS, settings, slack_set_up
from app.database import AsyncSessionLocal, engine, init_db
from app.services import host_settings, host_sign_of_life
from app.services.access_revocation import revocation_sweep
from app.services.supervisor_sessions.reconcile import reconcile_supervisor_sessions
from app.services.agent_bridge.attachments import agent_bridge_attachment_service
from app.services.database_writes import database_writes
from app.services.github_dispatch_scheduler import github_dispatch_scheduler
from app.services.github_offline import warn_ignored_github_api_base
from app.services.github_rate_limit_history import GithubRateLimitHistory
from app.services.github_rate_limit_service import github_rate_limit_service
from app.services.host_response_times import TimeRequests, response_times
from app.services.installation.runner import installation_runner_lifespan
from app.services.host_levels import host_levels
from app.services.host_reader import host_reader
from app.services.host_time_away import time_away
from app.services.memory_diagnostics import memory_diagnostics
from app.services.campaign_finish_service import poller as campaign_finish_poller
from app.services.campaign_reading_job import campaign_reading_job
from app.services.campaign_snapshot_service import stop_live_snapshot_reads
from app.services.conversation.slack.adapter import SlackChannel
from app.services.conversation.slack.client import SlackClient
from app.services.conversation.worker import conversation_lifespan
from app.services.test_instance_campaign_service import test_instance_campaign_poller
from app.services.supervisor_caller import supervisor_header_gate

logger = logging.getLogger(__name__)


class CallbackAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path, _, _ = args[2].partition("?")
            if path in {"/auth/callback", f"{settings.api_v1_prefix}/health/host/settings",
                        f"{settings.api_v1_prefix}/health/host/sign-of-life/test"}:
                record.args = (*args[:2], path, *args[3:])
        return True


def warn_retired_settings() -> None:
    """One line for each retired setting that is still set. The value can be anything, so it is not logged."""
    for name in RETIRED_SETTINGS:
        if getattr(settings, name) is not None:
            logger.warning("%s is no longer used. Remove it from the settings.", name.upper())


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    warn_legacy_environment()
    warn_ignored_github_api_base(settings)
    warn_retired_settings()
    history = GithubRateLimitHistory(AsyncSessionLocal)
    async with AsyncExitStack() as cleanup:
        access_log = logging.getLogger("uvicorn.access")
        callback_filter = CallbackAccessLogFilter()
        access_log.addFilter(callback_filter)
        cleanup.callback(access_log.removeFilter, callback_filter)
        await cleanup.enter_async_context(memory_diagnostics(
            enabled=settings.memory_diagnostics_enabled,
            interval_seconds=settings.memory_diagnostics_interval_seconds,
        ))
        cleanup.push_async_callback(engine.dispose)
        cleanup.push_async_callback(stop_live_snapshot_reads)
        cleanup.push_async_callback(history.close)
        cleanup.callback(setattr, github_rate_limit_service, "window_observer", github_rate_limit_service.window_observer)
        with history.install_on_startup():
            await init_db()
        # Provider recovery needs the migrated database and retargeted backup index.
        # It must finish before cleanup or autonomous services start.
        from app.services.provider_upgrade import upgrade_providers
        await upgrade_providers()
        try:
            async with AsyncSessionLocal() as db:
                await agent_bridge_attachment_service.cleanup_expired(db)
        except Exception:
            logger.exception("Failed to clean up expired Agent Bridge attachments")
        if history.marker_id is not None:
            github_rate_limit_service.window_observer = history.observe
        from app.services.cc_bridge.pty_relay import close_all_relays
        cleanup.push_async_callback(close_all_relays)
        cleanup.push_async_callback(github_dispatch_scheduler.shutdown)
        if settings.test_instance:
            cleanup.push_async_callback(test_instance_campaign_poller.shutdown)
            # A test instance runs no autonomous dispatch and must not signal
            # tmux clients that belong to other servers on the host.
            logger.warning("Test instance: dispatch scheduler and relay cleanup are off")
            await test_instance_campaign_poller.start()
        else:
            # Expected rounds are registered before their tasks start. A failed start cannot look alive.
            host_sign_of_life.progress.configure({
                "dispatch-watch": max(180, 3 * settings.github_dispatch_interval_seconds),
                "time-away": 90, "host-reader": 180, "host-levels": 180,
                "supervisor-reconcile": 90, "installation": settings.installation_check_interval_seconds + 120,
                "revocation": 60, "response-delay": 60, "response-minute": 180, "response-writer": 180,
                "campaign-reading": 180, "campaign-finish": 60,
            })
            cleanup.callback(host_sign_of_life.progress.configure, {})
            await cleanup.enter_async_context(database_writes.running())  # it also watches the start of the others
            await cleanup.enter_async_context(time_away.running())  # first: the timers of the scheduler need it
            await cleanup.enter_async_context(reconcile_supervisor_sessions(AsyncSessionLocal))
            slack = SlackChannel(SlackClient(
                settings.slack_bot_token.strip(), settings.slack_app_token.strip())) if slack_set_up(settings) else None
            await cleanup.enter_async_context(conversation_lifespan(AsyncSessionLocal, {"slack": slack} if slack else {}))
            if slack:
                await cleanup.enter_async_context(slack.running(AsyncSessionLocal))
            # The host is read once before the scheduler can start new work.
            await cleanup.enter_async_context(host_levels.running(host_reader))
            try:
                await github_dispatch_scheduler.start()
            except Exception:
                logger.exception("Failed to start autonomous GitHub dispatch scheduler")
            # Clean up any orphaned relay processes from previous runs
            from app.services.cc_bridge.pty_relay import cleanup_orphaned_relays
            cleanup_orphaned_relays()
            await cleanup.enter_async_context(installation_runner_lifespan())
            await cleanup.enter_async_context(revocation_sweep())
            await cleanup.enter_async_context(response_times.running())
            # Not in a test instance: it stores its readings offline, from its seed (#2848).
            await cleanup.enter_async_context(campaign_reading_job.poller())
        await cleanup.enter_async_context(campaign_finish_poller())
        if not settings.test_instance:
            await cleanup.enter_async_context(host_sign_of_life.running(
                host_settings.sign_of_life_url, lambda: github_dispatch_scheduler.rounds_current()))
        yield


# Create FastAPI application
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)
app.router.routes[:] = [
    protect_api_documentation(route)
    if isinstance(route, Route) and route.path in API_DOCUMENTATION_PATHS else route
    for route in app.router.routes
]

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=settings.cors_methods,
    allow_headers=settings.cors_headers,
)
app.add_middleware(MobileSessionAuthority, api_prefix=settings.api_v1_prefix)
# Added after the other two, so it also sees their refusals.
app.add_middleware(AuthNoStore, api_prefix=settings.api_v1_prefix)
# Added last: the time of a request includes the other middleware.
app.add_middleware(TimeRequests, times=response_times)

# Include API routers
app.include_router(api_v1_router, prefix=settings.api_v1_prefix,
                   dependencies=[Depends(supervisor_header_gate), Depends(require_read_authority)])


@app.get("/health", dependencies=[Depends(supervisor_header_gate), Depends(require_read_authority)])
async def health():
    """Does the controller run? Everyone can read it, so it says nothing else. /api/v1/health has the rest."""
    body: dict = {"status": "running"}
    if settings.test_instance:
        # The E2E harness checks that this server is its own run's instance.
        body["test_instance"] = {
            "root": settings.test_instance_root,
            "token": settings.test_instance_token,
        }
    return body

# Serve static files from the frontend build directory
frontend_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend", "dist")


HASHED_ASSET_CACHE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"


class FrontendFiles(StaticFiles):
    async def get_response(self, path, scope):
        await supervisor_header_gate(Request(scope))
        response = await super().get_response(path, scope)
        if path.lstrip("/").startswith("assets/"):
            response.headers["Cache-Control"] = HASHED_ASSET_CACHE
        else:
            response.headers["Cache-Control"] = REVALIDATE
        return response


async def database_busy_exception_handler(request, exc):
    """#1149: a lock that outlasts the busy timeout is retryable, so answer 503 instead of 500."""
    from app.services.sqlite_busy_retry import is_sqlite_busy

    # Every busy or locked code, extended ones included (262, a shared-cache table lock), not only the message text.
    if is_sqlite_busy(exc):
        logger.warning("database_busy path=%s", request.url.path)
        return JSONResponse({"detail": "database_busy"}, status_code=503, headers={"Retry-After": "1"})
    logger.error("Unhandled database error on %s", request.url.path, exc_info=exc)
    return PlainTextResponse("Internal Server Error", status_code=500)


def install_database_busy_handler(target: FastAPI) -> None:
    target.add_exception_handler(OperationalError, database_busy_exception_handler)


install_database_busy_handler(app)


async def spa_not_found_exception_handler(request, exc):
    """Serve the SPA for UI routes without erasing API error details or masking missing assets."""
    if request.url.path.startswith((settings.api_v1_prefix, "/assets/")):
        return JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )
    return FileResponse(
        os.path.join(frontend_path, "index.html"),
        status_code=200,
        headers={"Cache-Control": REVALIDATE},
    )


async def root():
    """Root endpoint fallback when frontend is not built. Everyone can read it, so it names no version."""
    return {"name": settings.app_name, "message": "Frontend not found. Please build the frontend."}


def serve_start_page(target: FastAPI, build: str) -> None:
    if os.path.exists(build):
        target.mount("/", FrontendFiles(directory=build, html=True), name="frontend")
        target.add_exception_handler(404, spa_not_found_exception_handler)
    else:
        target.add_api_route("/", root, methods=["GET"], dependencies=[Depends(supervisor_header_gate)])


serve_start_page(app, frontend_path)
