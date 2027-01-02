"""Main API router for v1 endpoints."""
from dataclasses import asdict

from fastapi import APIRouter, Depends
from .config import router as config_router
from .projects import router as projects_router
from .cli import router as cli_router
from .mcp import router as mcp_router
from .commands import router as commands_router
from .plugins import router as plugins_router
from .hooks import router as hooks_router
from .permissions import router as permissions_router
from .agents import router as agents_router
from .backup import router as backup_router
from .output_styles import router as output_styles_router
from .statusline import router as statusline_router
from .sessions import router as sessions_router
from .usage import router as usage_router
from .memory import router as memory_router
from .context import router as context_router
from .phone_notifications import router as phone_notifications_router
from .plans import router as plans_router
from .agent_mail import router as agent_mail_router
from .agent_teams import router as agent_teams_router
from .campaign_asks import router as campaign_asks_router
from .campaigns import router as campaigns_router
from .conversation import router as conversation_router
from .conversation_agent import router as conversation_agent_router
from .operations import router as operations_router
from .installation import router as installation_router
from .factory import router as factory_router
from .factory_maintainer import router as factory_maintainer_router
from .factory_setup import router as factory_setup_router
from .factory_setup_proposals import router as setup_proposals_router
from .factory_supervisor import router as factory_supervisor_router
from .maintainer_messages import router as maintainer_messages_router
from . import supervisor_sessions
from .github_coordination import router as github_coordination_router
from .github_work_progress import router as github_work_progress_router
from .external_agent_mail import router as external_agent_mail_router
from .cc_bridge.router import router as cc_bridge_router
from .agent_bridge.router import router as agent_bridge_router
from .providers import router as providers_router
from .codex_config import router as codex_config_router
from .status import router as status_router
from .factory_maintenance import router as factory_maintenance_router
from .auth_github import router as auth_github_router
from .auth_github_device import router as auth_github_device_router
from .auth_local import router as auth_local_router
from .auth_sessions import router as auth_sessions_router
from .users import router as users_router
from .deps import apply_harness_scope, require_route_authority
from .harness_scope import router as harness_scope_router
from app.config import settings
from app.database import commit_before_answer
from app.services.heavy_read_admission import heavy_read_admission

# Apply the table once at each protected router's mount. Harness scope remains
# separate from the authority decision.
ROUTE_GUARD = [Depends(require_route_authority)]
SCOPED_ROUTE_GUARD = [Depends(require_route_authority), Depends(apply_harness_scope)]
SCOPED = [Depends(apply_harness_scope)]

# scope="function": it finishes after the route's handler and before the answer is sent.
router = APIRouter(dependencies=[Depends(commit_before_answer, scope="function")])


@router.get("/health")
async def health_check():
    """
    Health check endpoint.

    Returns:
        dict: Status information
    """
    # 'status' keeps its value: the factory deploy gate and scripts read it. #941's findings report as
    # 'health' (ok or degraded), the reason codes and the count of open findings.
    from app.services.operations_health_service import operations_health_service
    findings = await operations_health_service.health()
    return {
        "status": "ok",
        **findings,
        "name": settings.app_name,
        "version": settings.app_version,
        "read_admission": asdict(heavy_read_admission.health_limits(findings["reasons"])),
    }


# Include sub-routers
router.include_router(harness_scope_router, tags=["Harness Scope"])
router.include_router(config_router, dependencies=SCOPED_ROUTE_GUARD)
router.include_router(projects_router, dependencies=ROUTE_GUARD)
router.include_router(cli_router)
router.include_router(mcp_router, prefix="/mcp", tags=["MCP Servers"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(commands_router, dependencies=SCOPED_ROUTE_GUARD)
router.include_router(plugins_router, tags=["Plugins"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(hooks_router, tags=["Hooks"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(permissions_router, tags=["Permissions"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(agents_router, tags=["Agents"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(backup_router, tags=["Backup"], dependencies=ROUTE_GUARD)
router.include_router(output_styles_router, tags=["Output Styles"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(statusline_router, tags=["Status Line"], dependencies=ROUTE_GUARD)
router.include_router(sessions_router, tags=["Sessions"], dependencies=SCOPED)
router.include_router(usage_router, tags=["Usage"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(memory_router, tags=["Memory"], dependencies=SCOPED_ROUTE_GUARD)
router.include_router(context_router, tags=["Context"], dependencies=SCOPED)
router.include_router(plans_router, tags=["Plans"], dependencies=SCOPED)
router.include_router(agent_mail_router, prefix="/agent-mail", tags=["Agent Mail"], dependencies=ROUTE_GUARD)
router.include_router(agent_teams_router, prefix="/agent-teams", tags=["Agent Teams"], dependencies=ROUTE_GUARD)
router.include_router(users_router, tags=["Users"], dependencies=ROUTE_GUARD)
router.include_router(auth_sessions_router, tags=["Authentication"])
router.include_router(auth_github_router, tags=["Authentication"])
router.include_router(auth_github_device_router, tags=["Authentication"])
router.include_router(auth_local_router, tags=["Authentication"])
router.include_router(campaigns_router, prefix="/agent-teams", tags=["Agent Teams"], dependencies=ROUTE_GUARD)
router.include_router(campaign_asks_router, prefix="/agent-teams", tags=["Agent Teams"], dependencies=ROUTE_GUARD)
router.include_router(operations_router)
router.include_router(installation_router, dependencies=ROUTE_GUARD)
router.include_router(factory_router, prefix="/factory", tags=["Factory"], dependencies=ROUTE_GUARD)
router.include_router(factory_setup_router, dependencies=ROUTE_GUARD)
router.include_router(setup_proposals_router, dependencies=ROUTE_GUARD)
router.include_router(factory_supervisor_router, prefix="/factory", tags=["Factory"], dependencies=ROUTE_GUARD)
router.include_router(factory_maintainer_router, prefix="/factory", tags=["Factory"], dependencies=ROUTE_GUARD)
router.include_router(maintainer_messages_router, tags=["Maintainer Messages"], dependencies=ROUTE_GUARD)
router.include_router(
    supervisor_sessions.router, prefix="/supervisor-sessions", tags=["Supervisor Sessions"],
    dependencies=ROUTE_GUARD,
)
router.include_router(conversation_router, prefix="/conversation", tags=["Conversation"], dependencies=ROUTE_GUARD)
router.include_router(conversation_agent_router, prefix="/conversation", tags=["Conversation"], dependencies=ROUTE_GUARD)
router.include_router(github_coordination_router, prefix="/agent-teams", tags=["Agent Teams"], dependencies=ROUTE_GUARD)
router.include_router(github_work_progress_router, prefix="/agent-teams", tags=["Agent Teams"])
router.include_router(external_agent_mail_router, prefix="/external/agent-mail", tags=["External Agent Mail"], dependencies=ROUTE_GUARD)
router.include_router(cc_bridge_router, prefix="/cc-bridge", tags=["CC Bridge"], dependencies=ROUTE_GUARD)
router.include_router(agent_bridge_router, prefix="/agent-bridge", tags=["Agent Bridge"], dependencies=ROUTE_GUARD)
router.include_router(providers_router, tags=["Providers"], dependencies=ROUTE_GUARD)
router.include_router(codex_config_router, tags=["Codex Config"], dependencies=ROUTE_GUARD)
router.include_router(status_router, tags=["Status"])
router.include_router(phone_notifications_router, dependencies=ROUTE_GUARD)
router.include_router(factory_maintenance_router, prefix="/agent-teams", tags=["Agent Teams"], dependencies=ROUTE_GUARD)
