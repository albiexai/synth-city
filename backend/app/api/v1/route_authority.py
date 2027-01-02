"""Declarative authority inventory for the v1 API.

These entries describe the Step 1 holders. The mounted routes retain their
existing enforcement until the later authority work switches them over.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute

from app.config import settings

try:
    from fastapi.routing import iter_route_contexts
except ImportError:
    # Older FastAPI releases flatten include_router into effective routes.
    iter_route_contexts = iter


TargetKind = Literal["preset", "scope", "work_item", "campaign", "design_finding", "workspace", "slot", "pane", "member"]


@dataclass(frozen=True)
class Authority:
    holder: Literal["admin", "team_director", "any_user", "agent", "agent_or_team_director", "settings", "open"]
    targets: tuple[tuple[TargetKind, str], ...] = ()
    confirm: str | None = None
    reason: str | None = None
    inline: bool = False
    allow_admin_without_directorship: bool = False
    allow_user_session: bool = False
    allow_mail_session: bool = False
    # Also record a refusal by the table guard in the route's own ledger ("mail_wake": mail_wake_attempts).
    refusal_audit: Literal["mail_wake"] | None = None


_SETTINGS = Authority("settings")
_MAIL_SESSION = Authority("agent", reason="Agent Mail session and the route's existing session authority checks.")
_EXTERNAL_ACTOR_REASON = "External actor credential with route-specific authority checks."
_EXTERNAL_ACTOR = Authority("agent", reason=_EXTERNAL_ACTOR_REASON, inline=True)
_MAINTAINER = Authority("agent", reason="The maintainer's token, checked by maintainer_caller.", inline=True)

# The entries are relative to the configured v1 mount. Keys exported below
# match FastAPI's path_format, which omits converters such as :path.
_V1_AUTHORITIES: dict[tuple[str, str], Authority] = {
    ("POST", "/supervisor-sessions"): Authority("any_user"),
    ("POST", "/supervisor-sessions/{session_id}/stop"): Authority("any_user"),
    ("POST", "/supervisor-sessions/{session_id}/restart"): Authority("any_user"),
    ("POST", "/supervisor-sessions/{session_id}/attachments"): Authority("any_user"),
    ("DELETE", "/supervisor-sessions/{session_id}/attachments/{attachment_id}"): Authority("any_user"),
    ("POST", "/supervisor-sessions/{session_id}/attachments/{attachment_id}/paste"): Authority("any_user"),
    ("WEBSOCKET", "/supervisor-sessions/{session_id}/terminal"): Authority("any_user", inline=True),

    # conversation: the handler checks whose link it is
    ("POST", "/conversation/link-codes"): Authority("any_user"),
    ("PUT", "/conversation/links/{link_id}/unprompted"): Authority("any_user"),
    ("DELETE", "/conversation/links/{link_id}"): Authority("any_user"),
    ("POST", "/conversation/replies"): Authority(
        "agent", reason="A managed Supervisor's own pane, checked by require_replying_supervisor.", inline=True,
    ),
    ("POST", "/conversation/confirmations/{reference}/claim"): Authority(
        "agent", reason="A managed Supervisor's own pane, checked by require_replying_supervisor.", inline=True,
    ),

    # user sessions
    ("GET", "/auth/status"): Authority("open", reason="Public sign-in availability."),
    ("GET", "/auth/me"): Authority("any_user"),
    ("POST", "/auth/sign-out"): Authority("any_user"),
    ("POST", "/auth/sign-out-everywhere"): Authority("any_user"),
    ("GET", "/auth/sessions"): Authority("any_user"),
    ("DELETE", "/auth/sessions/{id}"): Authority("any_user"),
    ("POST", "/auth/github/web/start"): Authority("open", reason="Start a configured browser sign-in."),
    ("POST", "/auth/github/web/complete"): Authority("open", reason="Validate the signed state before exchanging a browser code."),
    ("POST", "/auth/github/device/start"): Authority("open", reason="Start a configured device sign-in within its attempt limits."),
    ("POST", "/auth/github/device/poll"): Authority("open", reason="Poll a live device sign-in by its opaque handle."),
    ("POST", "/auth/local/complete"): Authority("open", reason="Redeem a one-time code, only on a local request."),

    ("PATCH", "/health/host/settings"): Authority("admin", reason="Change the factory host monitoring policy."),
    ("POST", "/health/host/exceptions"): Authority("admin", reason="Start new work despite one host problem."),
    ("DELETE", "/health/host/exceptions/{exception_id}"): Authority("admin", reason="Let a host problem hold work again."),
    ("POST", "/health/host/sign-of-life/test"): Authority("admin", reason="Test the configured sign of life address."),

    # users
    ("POST", "/users"): Authority("admin", reason="Factory user management."),
    ("PATCH", "/users/{user_id}"): Authority("admin", reason="Factory user management."),
    ("DELETE", "/users/{user_id}"): Authority("admin", reason="Factory user management."),
    ("POST", "/users/bootstrap/claim"): Authority("admin", reason="Bootstrap claim also requires the emergency key or a local session."),
    ("DELETE", "/users/bootstrap/claim"): Authority("admin", reason="Bootstrap unclaim also requires the emergency key or a local session."),

    # config
    ("PUT", "/config/settings"): _SETTINGS,
    ("POST", "/config/validate-settings"): _SETTINGS,

    # installation
    ("POST", "/installation/checks/refresh"): _SETTINGS,
    ("POST", "/installation/fixes/{action_id}"): Authority(
        "admin", confirm="FIX", reason="Run an installation operation as a factory admin.",
    ),

    # projects
    ("POST", "/projects"): _SETTINGS,
    ("POST", "/projects/discover"): _SETTINGS,
    ("PUT", "/projects/active"): _SETTINGS,
    ("DELETE", "/projects/active"): _SETTINGS,
    ("DELETE", "/projects/{project_id}"): _SETTINGS,

    # mcp
    ("POST", "/mcp/servers"): _SETTINGS,
    ("PUT", "/mcp/servers/{name}"): _SETTINGS,
    ("DELETE", "/mcp/servers/{name}"): _SETTINGS,
    ("POST", "/mcp/servers/{name}/toggle"): _SETTINGS,
    ("POST", "/mcp/servers/{name}/test"): _SETTINGS,
    ("POST", "/mcp/servers/test-all"): _SETTINGS,
    ("POST", "/mcp/servers/{name}/auth/start"): _SETTINGS,
    ("PUT", "/mcp/approval-settings"): _SETTINGS,
    ("POST", "/mcp/registry/install"): _SETTINGS,

    # commands
    ("POST", "/commands"): _SETTINGS,
    ("PUT", "/commands/{scope}/{path}"): _SETTINGS,
    ("DELETE", "/commands/{scope}/{path}"): _SETTINGS,

    # plugins
    ("POST", "/plugins/marketplaces"): _SETTINGS,
    ("DELETE", "/plugins/marketplaces/{name}"): _SETTINGS,
    ("POST", "/plugins/marketplace/{name}/update"): _SETTINGS,
    ("PUT", "/plugins/marketplace/{name}/auto-update"): _SETTINGS,
    ("POST", "/plugins/update-all"): _SETTINGS,
    ("POST", "/plugins/{name}/update"): _SETTINGS,
    ("POST", "/plugins/install"): _SETTINGS,
    ("POST", "/plugins/{name}/toggle"): _SETTINGS,
    ("DELETE", "/plugins/{name}"): _SETTINGS,

    # hooks
    ("POST", "/hooks"): _SETTINGS,
    ("PUT", "/hooks/{hook_id}"): _SETTINGS,
    ("DELETE", "/hooks/{hook_id}"): _SETTINGS,

    # permissions
    ("PUT", "/permissions/settings"): _SETTINGS,
    ("POST", "/permissions"): _SETTINGS,
    ("PUT", "/permissions/{rule_id}"): _SETTINGS,
    ("DELETE", "/permissions/{rule_id}"): _SETTINGS,

    # agents
    ("POST", "/agents/skills/{location}/{name}/install"): _SETTINGS,
    ("POST", "/agents/skills/registry/install"): _SETTINGS,
    ("POST", "/agents"): _SETTINGS,
    ("PUT", "/agents/{scope}/{name}"): _SETTINGS,
    ("DELETE", "/agents/{scope}/{name}"): _SETTINGS,

    # backup
    ("POST", "/backup/create"): _SETTINGS,
    ("POST", "/backup/{backup_id}/validate"): _SETTINGS,
    ("POST", "/backup/{backup_id}/restore"): _SETTINGS,
    ("POST", "/backup/{backup_id}/install-dependencies"): _SETTINGS,
    ("DELETE", "/backup/{backup_id}"): _SETTINGS,

    # output styles
    ("POST", "/output-styles"): _SETTINGS,
    ("PUT", "/output-styles/{scope}/{name}"): _SETTINGS,
    ("DELETE", "/output-styles/{scope}/{name}"): _SETTINGS,

    # statusline
    ("PUT", "/statusline"): _SETTINGS,
    ("POST", "/statusline/apply-preset/{preset_id}"): _SETTINGS,
    ("POST", "/statusline/script"): _SETTINGS,
    ("POST", "/statusline/preview"): _SETTINGS,
    ("POST", "/statusline/apply-powerline/{preset_id}"): _SETTINGS,

    # usage
    ("POST", "/usage/cache/invalidate"): _SETTINGS,

    # memory
    ("PUT", "/memory/file"): _SETTINGS,
    ("DELETE", "/memory/file"): _SETTINGS,
    ("POST", "/memory/rules"): _SETTINGS,

    # agent mail
    ("POST", "/agent-mail/required-check-watch"): _MAIL_SESSION,
    ("PATCH", "/agent-mail/members/{member_id}"): _SETTINGS,
    ("POST", "/agent-mail/supervisor/messages"): _MAIL_SESSION,
    ("POST", "/agent-mail/messages"): _MAIL_SESSION,
    ("POST", "/agent-mail/broadcasts"): Authority(
        "admin", reason="Factory-level Mail broadcast with no team target in the route.",
    ),
    ("POST", "/agent-mail/preflight-request"): _MAIL_SESSION,
    ("PUT", "/agent-mail/work-items/{work_item_id}/difficulty"): Authority(
        "agent", (("work_item", "work_item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-mail/approval-requests"): _MAIL_SESSION,
    ("POST", "/agent-mail/decisions"): _MAIL_SESSION,
    ("POST", "/agent-mail/effort-extensions"): _MAIL_SESSION,
    ("POST", "/agent-mail/continuation-decisions"): _MAIL_SESSION,
    ("POST", "/agent-mail/messages/{message_id}/read"): _MAIL_SESSION,
    ("POST", "/agent-mail/messages/{message_id}/ack"): _MAIL_SESSION,
    ("PATCH", "/agent-mail/sessions/{session_id}/wake-participation"): Authority(
        "admin", reason="The route identifies a Mail session, not a supported team target.",
    ),
    ("POST", "/agent-mail/members/{member_id}/queue-inbox-check"): Authority(
        "agent_or_team_director", (("member", "member_id"),), refusal_audit="mail_wake",
    ),
    ("POST", "/agent-mail/agent/register"): Authority(
        "open", reason="Initial agent registration precedes credential issuance; rebind and pane checks remain in the handler.",
    ),
    ("POST", "/agent-mail/agent/close"): _MAIL_SESSION,
    ("POST", "/agent-mail/sessions/retire-dead-pane"): Authority(
        "admin", reason="The pane identity is supplied in the body and has no route target.",
    ),
    ("POST", "/agent-mail/hooks/session-start"): Authority(
        "open", reason="Native session-start accepts tokenless hooks; protected Mail content keeps its existing checks.",
    ),
    ("POST", "/agent-mail/hooks/user-prompt-submit"): Authority(
        "open", reason="Native prompt hooks accept tokenless requests; protected Mail content keeps its existing checks.",
    ),
    ("POST", "/agent-mail/hooks/session-end"): Authority(
        "open", reason="Tokenless native session-end acts on the session key from the request.",
    ),
    ("POST", "/agent-mail/hooks/input-wait"): Authority(
        "open", reason="Native input-wait hook relies on the kernel-derived pane identity.",
    ),
    ("POST", "/agent-mail/hooks/pre-tool-use"): Authority(
        "open", reason="Native pre-tool hook uses the local pane binding to identify the member.",
    ),
    ("POST", "/agent-mail/hooks/post-tool-use"): Authority(
        "open", reason="Tokenless native post-tool-use acts on the session key from the request.",
    ),
    ("POST", "/agent-mail/install/claude-code/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/claude-code/uninstall"): _SETTINGS,
    ("POST", "/agent-mail/install/codex/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/codex/uninstall"): _SETTINGS,
    ("POST", "/agent-mail/install/muse/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/muse/uninstall"): _SETTINGS,
    ("POST", "/agent-mail/install/antigravity/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/antigravity/uninstall"): _SETTINGS,
    ("POST", "/agent-mail/install/copilot/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/copilot/uninstall"): _SETTINGS,
    ("POST", "/agent-mail/install/opencode/apply"): _SETTINGS,
    ("POST", "/agent-mail/install/opencode/uninstall"): _SETTINGS,

    # agent teams
    ("PUT", "/agent-teams/presets/{preset_id}/supervisor"): Authority("team_director", (("preset", "preset_id"),)),

    # factory delivery
    ("PATCH", "/agent-teams/github-scopes/{scope_id}/delivery-policy"): Authority(
        "team_director", (("scope", "scope_id"),),
    ),
    ("PATCH", "/agent-teams/github-work-items/{item_id}/delivery-policy"): Authority(
        "team_director", (("work_item", "item_id"),),
    ),

    # agent teams
    ("POST", "/agent-teams/git-credential"): Authority(
        "agent", reason="Repository credential issuance requires a current workspace lease and its verified local owner.",
    ),
    ("POST", "/agent-teams/dispatch-status"): _MAIL_SESSION,
    ("POST", "/agent-teams/github-work-items/{item_id}/continuation-requests"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/approval-requests/{request_id}/cancel"): Authority(
        "team_director", (("work_item", "item_id"),),
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/continuation-requests/{request_id}/cancel"): Authority(
        "agent_or_team_director", (("work_item", "item_id"),),
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/checkpoint-release"): Authority(
        "team_director", (("work_item", "item_id"),),
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/cancel"): Authority(
        "team_director", (("work_item", "item_id"),),
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/ack"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/claim-continuation"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/presets"): Authority("any_user"),
    ("POST", "/agent-teams/presets/{preset_id}/directors"): Authority(
        "team_director", (("preset", "preset_id"),), allow_admin_without_directorship=True,
    ),
    ("DELETE", "/agent-teams/presets/{preset_id}/directors/{user_id}"): Authority(
        "team_director", (("preset", "preset_id"),),
    ),
    ("POST", "/agent-teams/presets/from-agent-mail"): Authority("any_user"),
    ("POST", "/agent-teams/presets/from-agent-bridge"): Authority("any_user"),
    ("PATCH", "/agent-teams/presets/{preset_id}"): Authority("team_director", (("preset", "preset_id"),)),
    ("PUT", "/agent-teams/presets/{preset_id}/dispatch-pause"): Authority(
        "team_director", (("preset", "preset_id"),),
    ),
    ("PUT", "/agent-teams/presets/{preset_id}/leader"): Authority("team_director", (("preset", "preset_id"),)),
    ("DELETE", "/agent-teams/presets/{preset_id}"): Authority("admin", (("preset", "preset_id"),)),
    ("POST", "/agent-teams/presets/{preset_id}/github-scopes"): Authority(
        "team_director", (("preset", "preset_id"),),
    ),
    ("PATCH", "/agent-teams/github-scopes/{scope_id}"): Authority("team_director", (("scope", "scope_id"),)),
    ("PATCH", "/agent-teams/github-scopes/{scope_id}/continuation-policy"): Authority(
        "team_director", (("scope", "scope_id"),),
    ),
    ("DELETE", "/agent-teams/github-scopes/{scope_id}"): Authority("team_director", (("scope", "scope_id"),)),
    # #2073 (IH-4b): only this team's Directors acknowledge its readiness warnings; admins add themselves first.
    ("POST", "/agent-teams/github-scopes/{scope_id}/readiness-warnings/{code}/acknowledge"): Authority(
        "team_director", (("scope", "scope_id"),),
    ),
    ("POST", "/agent-teams/github-scopes/{scope_id}/workspaces"): Authority(
        "team_director", (("scope", "scope_id"),),
    ),
    ("POST", "/agent-teams/github-scopes/{scope_id}/workspaces/{workspace_id}/reprobe"): Authority(
        "team_director", (("scope", "scope_id"), ("workspace", "workspace_id")),
    ),
    ("POST", "/agent-teams/github-scopes/{scope_id}/workspaces/{workspace_id}/force-release"): Authority(
        "team_director", (("scope", "scope_id"), ("workspace", "workspace_id")),
    ),
    ("PUT", "/agent-teams/github-work-items/{work_item_id}/difficulty"): Authority(
        "team_director", (("work_item", "work_item_id"),),
    ),
    ("POST", "/agent-teams/github-work-items/{work_item_id}/retry"): Authority(
        "agent_or_team_director", (("work_item", "work_item_id"),),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/resume-attempt"): Authority(
        "team_director", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/github-work-items/{work_item_id}/abandon"): Authority(
        "team_director", (("work_item", "work_item_id"),),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/duplicate"): Authority("any_user", (("preset", "preset_id"),)),
    ("POST", "/agent-teams/presets/{preset_id}/slots"): Authority("team_director", (("preset", "preset_id"),)),
    ("PATCH", "/agent-teams/slots/{slot_id}"): Authority("team_director", (("slot", "slot_id"),)),
    ("DELETE", "/agent-teams/slots/{slot_id}"): Authority("team_director", (("slot", "slot_id"),)),
    ("POST", "/agent-teams/presets/{preset_id}/slots/reorder"): Authority(
        "team_director", (("preset", "preset_id"),),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/plan-launch"): Authority(
        "agent_or_team_director", (("preset", "preset_id"),),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/launch/plan"): Authority(
        "agent_or_team_director", (("preset", "preset_id"),),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/launch"): Authority("team_director", (("preset", "preset_id"),)),
    ("POST", "/agent-teams/github-work-items/{item_id}/scope-amendments"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/revision-reviews"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/head-reviews"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/revision-reviews/{review_id}/withdraw"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/submitted-revision/settle-accepted"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/leader-recovery/cancel-revision"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/leader-recovery/finalize-merged/preview"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/leader-recovery/finalize-merged"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/leader-recovery/end-stopped"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("POST", "/agent-teams/github-work-items/{item_id}/submitted-revision/end"): Authority(
        "agent", (("work_item", "item_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),

    # campaigns
    ("GET", "/agent-teams/{preset_id}/campaign/start"): Authority("team_director", (("preset", "preset_id"),)),
    ("POST", "/agent-teams/{preset_id}/campaign"): Authority(
        "team_director", (("preset", "preset_id"),), confirm="START",
    ),
    ("PATCH", "/agent-teams/{preset_id}/campaign/start"): Authority("team_director", (("preset", "preset_id"),)),
    ("PATCH", "/agent-teams/campaigns/{campaign_id}/selector"): Authority(
        "team_director", (("campaign", "campaign_id"),), confirm="CORRECT",
    ),
    ("GET", "/agent-teams/campaigns/{campaign_id}/finish"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),
    ("PATCH", "/agent-teams/campaigns/{campaign_id}/finish/time-limit"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),
    ("POST", "/agent-teams/campaigns/{campaign_id}/finish/freeze-now"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),
    ("POST", "/agent-teams/campaigns/{campaign_id}/finish"): Authority(
        "team_director", (("campaign", "campaign_id"),), confirm="FINISH",
    ),
    ("POST", "/agent-teams/campaigns/{campaign_id}/snapshot/recompute"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),
    ("POST", "/agent-teams/campaigns/{campaign_id}/pace-summary"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),
    ("POST", "/agent-teams/campaign-summaries/{request_id}"): _MAIL_SESSION,
    ("POST", "/agent-teams/campaign-design-reviews/{review_id}/verdict"): _MAIL_SESSION,
    ("POST", "/agent-teams/campaign-design-findings/{finding_id}/accept"): Authority(
        "team_director", (("design_finding", "finding_id"),),
    ),
    ("POST", "/agent-teams/campaigns/{campaign_id}/design-delivery/{scope_id}/{issue_number}/accept"): Authority(
        "team_director", (("campaign", "campaign_id"), ("scope", "scope_id")),
    ),

    # campaign asks
    ("POST", "/agent-teams/campaigns/{campaign_id}/asks"): Authority("team_director", (("campaign", "campaign_id"),)),
    ("POST", "/agent-teams/campaigns/{campaign_id}/asks/{request_id}/lesson"): Authority(
        "team_director", (("campaign", "campaign_id"),),
    ),

    # factory
    ("POST", "/factory/setup-preflight"): Authority("admin"),
    ("POST", "/factory/setup-proposals"): Authority("agent", inline=True,
        reason="A managed Supervisor's own pane, checked by require_replying_supervisor."),
    ("POST", "/factory/setup-proposals/{proposal_id}/preview"): Authority("admin", reason="Only the signed-in admin owner of this Supervisor can preview."),
    ("POST", "/factory/setup-proposals/{proposal_id}/approve"): Authority("admin", reason="Only the original signed-in admin owner can approve the plan."),
    ("POST", "/factory/setup-proposals/{proposal_id}/decline"): Authority("admin", reason="Only the original signed-in admin owner can decline the proposal."),
    ("POST", "/factory/setups/preview"): Authority("admin", reason="Preview requires a signed-in admin."),
    ("POST", "/factory/setups"): Authority("admin", reason="Setup requires a signed-in admin."),
    ("PUT", "/factory/supervisor"): Authority("admin", reason="Bind the factory Supervisor, the admin's own delegate."),
    ("POST", "/factory/maintainer"): Authority("admin", reason="An admin decides who the factory's maintainer is."),
    ("POST", "/factory/maintainer/{maintainer_id}/renew"): Authority("admin", reason="Renew the maintainer's token."),
    ("POST", "/factory/maintainer/{maintainer_id}/end"): Authority("admin", reason="End the factory's maintainer."),
    ("POST", "/factory/review-acceptances"): Authority(
        "admin", reason="The work item is supplied in the body and has no route target.",
    ),

    # github coordination
    ("POST", "/agent-teams/github-scopes/{scope_id}/owner-followups"): Authority(
        "agent", (("scope", "scope_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("PUT", "/agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition"): Authority(
        "agent_or_team_director", (("scope", "scope_id"), ("work_item", "work_item_id")),
    ),
    ("DELETE", "/agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition"): Authority(
        "agent_or_team_director", (("scope", "scope_id"), ("work_item", "work_item_id")),
    ),
    ("POST", "/agent-teams/github-scopes/{scope_id}/operator-action-contexts/prepare"): Authority(
        "agent", (("scope", "scope_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),
    ("PUT", "/agent-teams/github-scopes/{scope_id}/coordination-policy"): Authority(
        "team_director", (("scope", "scope_id"),),
    ),
    ("POST", "/agent-teams/github-scopes/{scope_id}/coordination-assessments"): Authority(
        "agent", (("scope", "scope_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),

    # github work progress
    ("POST", "/agent-teams/github-pull-summaries/{scope_id}/{pull_number}/publish"): Authority(
        "agent", (("scope", "scope_id"),), reason="Agent Mail session and the route's existing session authority checks.",
    ),

    # external agent mail
    ("POST", "/external/agent-mail/actors"): Authority(
        "settings", allow_user_session=True,
        reason="A signed-in user can provision their own tab actor, and an admin on the factory's computer can register "
               "an outside tool. Other registration uses settings authority.",
    ),
    ("PUT", "/external/agent-mail/actors/{actor_id}/owner"): Authority(
        "admin", reason="Assign a Supervisor actor to a user.",
    ),
    ("POST", "/external/agent-mail/actors/{actor_id}/revoke"): Authority("admin"),
    ("POST", "/external/agent-mail/actors/{actor_id}/rotate"): Authority("admin"),
    ("POST", "/external/agent-mail/actors/{actor_id}/restore"): Authority("admin"),
    ("POST", "/external/agent-mail/supervisor-checkin"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/messages"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/campaign-summaries/{request_id}"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/broadcasts"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/context-requests"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/handoffs"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/threads/{message_id}/replies"): _EXTERNAL_ACTOR,
    ("PUT", "/external/agent-mail/work-items/{work_item_id}/difficulty"): Authority(
        "agent", (("work_item", "work_item_id"),), reason=_EXTERNAL_ACTOR_REASON, inline=True,
    ),
    ("POST", "/external/agent-mail/requests/{message_id}/ack"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/requests/{message_id}/actor-ack"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/maintainer-messages"): _EXTERNAL_ACTOR,
    ("POST", "/external/agent-mail/maintainer-messages/{message_id}/read"): _EXTERNAL_ACTOR,
    ("GET", "/maintainer/messages"): _MAINTAINER,
    ("POST", "/maintainer/messages"): _MAINTAINER,
    ("POST", "/maintainer/messages/{message_id}/read"): _MAINTAINER,

    # cc bridge
    ("GET", "/cc-bridge/token"): Authority("admin", (("pane", "target"),), inline=True),
    ("WEBSOCKET", "/cc-bridge/sessions/{target}/terminal"): Authority("admin", (("pane", "target"),), inline=True),
    ("POST", "/cc-bridge/sessions"): Authority("admin"),
    ("DELETE", "/cc-bridge/sessions/{target}"): Authority("admin", (("pane", "target"),)),

    # agent bridge
    ("WEBSOCKET", "/agent-bridge/sessions/{target}/terminal"): Authority(
        "admin", (("pane", "target"),), inline=True,
    ),
    ("POST", "/agent-bridge/sessions/{target}/attachments"): Authority(
        "agent_or_team_director", (("pane", "target"),), reason="authorized by an attachment ticket issued to the principal", inline=True,
    ),
    ("POST", "/agent-bridge/sessions/{target}/attachments/{attachment_id}/paste"): Authority(
        "admin", (("pane", "target"),), allow_mail_session=True,
        reason="Requires an attachment ticket and limits MCP sessions to their own live pane.",
    ),
    ("DELETE", "/agent-bridge/sessions/{target}/attachments/{attachment_id}"): Authority(
        "agent_or_team_director", (("pane", "target"),), reason="authorized by an attachment ticket issued to the principal", inline=True,
    ),
    ("POST", "/agent-bridge/sessions"): Authority("agent_or_team_director"),
    ("DELETE", "/agent-bridge/sessions/{target}"): Authority("admin", (("pane", "target"),)),

    # providers
    ("POST", "/providers/{provider_id}/mcp"): _SETTINGS,
    ("DELETE", "/providers/{provider_id}/mcp/{server_name}"): _SETTINGS,
    ("POST", "/providers/{provider_id}/plugins"): _SETTINGS,
    ("DELETE", "/providers/{provider_id}/plugins/{plugin_name}"): _SETTINGS,
    ("POST", "/providers/{provider_id}/plugins/{plugin_name}/enable"): _SETTINGS,
    ("POST", "/providers/{provider_id}/plugins/{plugin_name}/disable"): _SETTINGS,

    # codex config
    ("PATCH", "/codex-config"): _SETTINGS,
    ("PUT", "/codex-config"): _SETTINGS,

    # factory maintenance
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/end-stopped"): Authority(
        "team_director", (("preset", "preset_id"), ("work_item", "item_id")), allow_admin_without_directorship=True,
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/review-round-decision"): Authority(
        "team_director", (("preset", "preset_id"), ("work_item", "item_id")), allow_admin_without_directorship=True,
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/terminal-revisions/{revision_id}/reconcile"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/accepted-source-imports"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/resume-observation"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/integration-outcome"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/finalize-merged"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/recovery-merge"): Authority(
        "team_director", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
    ("POST", "/agent-teams/presets/{preset_id}/work-items/{item_id}/merge-accepted-delivery"): Authority(
        "admin", (("preset", "preset_id"), ("work_item", "item_id")),
    ),
}

ROUTE_AUTHORITY: dict[tuple[str, str], Authority] = {
    (method, settings.api_v1_prefix + path): authority
    for (method, path), authority in _V1_AUTHORITIES.items()
}

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_AUTHORITY_GET_PATHS = frozenset({
    "/auth/status",
    "/auth/me",
    "/auth/sessions",
    "/cc-bridge/token",
    "/agent-teams/{preset_id}/campaign/start",
    "/agent-teams/campaigns/{campaign_id}/finish",
    "/maintainer/messages",
})


def _route_dependencies(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for child in dependant.dependencies:
        yield from _route_dependencies(child)


def _director_action_dependencies(dependant: Dependant) -> list[Callable]:
    from .deps import require_director_action

    code = require_director_action().__code__
    return [
        dependency.call
        for dependency in _route_dependencies(dependant)
        if getattr(dependency.call, "__code__", None) is code
    ]


def _registered_route_entries() -> Iterator[tuple[tuple[str, str], Dependant]]:
    # Resolve actual mount prefixes and include-level dependencies. Defer this
    # import so the inventory can be used by individual routers.
    from .router import router

    for route in iter_route_contexts(router.routes):
        original = getattr(route, "original_route", route)
        if not isinstance(original, (APIRoute, APIWebSocketRoute)):
            continue
        path = route.path_format
        full_path = settings.api_v1_prefix + path
        if isinstance(original, APIWebSocketRoute):
            yield ("WEBSOCKET", full_path), route.dependant
            continue
        methods = route.methods - _READ_METHODS
        if "GET" in route.methods and path in _AUTHORITY_GET_PATHS:
            methods.add("GET")
        for method in sorted(methods):
            yield (method, full_path), route.dependant


def registered_routes() -> list[tuple[str, str]]:
    """Return authority-bearing methods and paths from the mounted router."""
    return [key for key, _dependant in _registered_route_entries()]
