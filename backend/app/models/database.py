"""SQLAlchemy database models."""
from datetime import datetime
from uuid import UUID, uuid4
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    String,
    Integer,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    JSON,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    false,
    func,
    literal,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Project(Base):
    """Project model for tracking Claude Code project directories."""

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_accessed: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )


class Backup(Base):
    """Backup model for storing configuration backup metadata."""

    __tablename__ = "backups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=True)
    file_path: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)  # "full", "user", "project"
    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)


class UpgradeReferenceStamp(Base):
    """A committed resource rewrite bound to an immutable v1 reference record."""

    __tablename__ = "upgrade_reference_stamps"

    reference_record_id: Mapped[str] = mapped_column(String, primary_key=True)
    resource: Mapped[str] = mapped_column(String, primary_key=True)
    move_journal_id: Mapped[str] = mapped_column(String, nullable=False)
    record_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Marketplace(Base):
    """Marketplace model for plugin marketplace configurations."""

    __tablename__ = "marketplaces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    last_synced: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )


class SessionCache(Base):
    """Cache for session metadata to avoid re-parsing JSONL files."""

    __tablename__ = "session_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    project_folder: Mapped[str] = mapped_column(String, index=True, nullable=False)
    project_name: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    modified_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    total_messages: Mapped[int] = mapped_column(Integer, nullable=False)
    total_tool_calls: Mapped[int] = mapped_column(Integer, nullable=False)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    file_hash: Mapped[str] = mapped_column(String, nullable=False)


class UsageCache(Base):
    """Cache for usage aggregation data to avoid re-parsing JSONL files."""

    __tablename__ = "usage_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cache_key: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    cache_type: Mapped[str] = mapped_column(String, index=True, nullable=False)  # daily, session, monthly, block, summary
    project_path: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)  # Aggregated usage data
    cached_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    file_hash: Mapped[str | None] = mapped_column(String, nullable=True)  # For cache invalidation


class MCPServerCache(Base):
    """Cache for MCP server connection status and tools."""

    __tablename__ = "mcp_server_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    server_scope: Mapped[str] = mapped_column(String, index=True, nullable=False)
    is_connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    mcp_server_name: Mapped[str | None] = mapped_column(String, nullable=True)
    mcp_server_version: Mapped[str | None] = mapped_column(String, nullable=True)
    tools: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    resources: Mapped[list | None] = mapped_column(JSON, nullable=True)
    prompts: Mapped[list | None] = mapped_column(JSON, nullable=True)
    resource_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    prompt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    capabilities: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    cached_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    config_hash: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint('server_name', 'server_scope', name='uix_server_name_scope'),
    )


class AgentTeamPreset(Base):
    """Saved roster of local agent slots that can be launched together."""

    __tablename__ = "agent_team_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("factory_users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    autonomy_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dispatch_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    dispatch_pause_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_paused_by: Mapped[str | None] = mapped_column(String, nullable=True)
    leader_slot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leader_ack_timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leader_ack_max_wait_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mail_request_unanswered_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    github_team_idle_timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    github_publish_summaries_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    github_owner_idle_timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    github_nudge_grace_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wake_followup_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    wake_followup_delay_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parent_issue_url: Mapped[str | None] = mapped_column(String, nullable=True)
    backlog_milestone: Mapped[str | None] = mapped_column(String, nullable=True)
    planned_decisions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    supervisor_actor_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_external_actors.id", ondelete="SET NULL"), nullable=True
    )
    supervisor_binding_source: Mapped[str | None] = mapped_column(String, nullable=True)
    supervisor_checkin_via: Mapped[str] = mapped_column(String, default="token", server_default="token", nullable=False)
    supervisor_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    supervisor_next_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    supervisor_note: Mapped[str | None] = mapped_column(String, nullable=True)
    supervisor_last_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    supervisor_grace_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Counts the binding writes of this team. A write that carries the version it reviewed cannot change a newer binding.
    supervisor_binding_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    supervisor_observed_status: Mapped[str | None] = mapped_column(String, nullable=True)


class AgentTeamSlot(Base):
    """One desired agent slot within a saved team preset."""

    __tablename__ = "agent_team_slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    preset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="CASCADE"), index=True, nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    repo_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    repo_path: Mapped[str] = mapped_column(String, nullable=False)
    repo_name: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    charter: Mapped[str | None] = mapped_column(String, nullable=True)
    ui_color: Mapped[str | None] = mapped_column(String, nullable=True)
    bootstrap_prompt: Mapped[str | None] = mapped_column(String, nullable=True)
    controlled_language_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    launch_mode: Mapped[str] = mapped_column(String, default="plain", nullable=False)
    launch_options: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    area_labels: Mapped[list | None] = mapped_column(JSON, nullable=True)
    expertise: Mapped[str | None] = mapped_column(String, nullable=True)
    capability_tier: Mapped[str | None] = mapped_column(String, nullable=True)
    workspace_trust_status: Mapped[str | None] = mapped_column(String, nullable=True)
    workspace_trust_target: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class AgentTeamLaunch(Base):
    """Audit record for an Agent Team launch request."""

    __tablename__ = "agent_team_launches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    preset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="CASCADE"), index=True, nullable=False
    )
    requested_by: Mapped[str | None] = mapped_column(String, nullable=True)
    plan_hash: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="running", nullable=False)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AgentTeamLaunchItem(Base):
    """Per-slot launch outcome for an Agent Team launch."""

    __tablename__ = "agent_team_launch_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    launch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_team_launches.id", ondelete="CASCADE"), index=True, nullable=False
    )
    slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
    session_name: Mapped[str | None] = mapped_column(String, nullable=True)
    tmux_target: Mapped[str | None] = mapped_column(String, nullable=True)
    message: Mapped[str | None] = mapped_column(String, nullable=True)
    block_code: Mapped[str | None] = mapped_column(String, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class TeamGithubScope(Base):
    """A GitHub repo an Agent Team watches for labeled issues."""

    __tablename__ = "team_github_scopes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    preset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="CASCADE"), index=True, nullable=False
    )
    repo_owner: Mapped[str] = mapped_column(String, nullable=False)
    repo_name: Mapped[str] = mapped_column(String, nullable=False)
    repo_path: Mapped[str] = mapped_column(String, nullable=False)
    dispatch_label: Mapped[str] = mapped_column(String, default="albiex-synth-city-ready", nullable=False)
    design_label: Mapped[str] = mapped_column(String, default="albiex-synth-city-design", nullable=False)
    design_review: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    merge_policy: Mapped[str] = mapped_column(String, default="human", nullable=False)
    review_hold_label: Mapped[str | None] = mapped_column(String, nullable=True)
    review_causes: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    delivery_policy: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}", nullable=False)
    # Legacy seeds can omit optional suite configuration. The scope API exposes an empty list in that case.
    test_suites: Mapped[list[dict] | None] = mapped_column(JSON, default=list, server_default="[]")
    size_exclusion_globs: Mapped[list[str] | None] = mapped_column(JSON, default=list, server_default="[]")
    # An issue that also has one of these is not started (#3543).
    other_ready_labels: Mapped[list[str] | None] = mapped_column(JSON, default=list, server_default="[]")
    delivery_policy_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    max_approval_rounds: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    max_concurrent_dispatched: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    max_verification_retries: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    max_review_rounds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_auto_merges_per_day: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    max_item_effort_minutes: Mapped[int] = mapped_column(Integer, default=120, server_default="120", nullable=False)
    merge_check_wait_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60", nullable=False)
    effort_extension_cap_minutes: Mapped[int] = mapped_column(Integer, default=30, server_default="30", nullable=False)
    effort_extension_cap_percent: Mapped[int] = mapped_column(Integer, default=25, server_default="25", nullable=False)
    max_plan_estimate_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    initial_paths_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    base_ref: Mapped[str] = mapped_column(String, default="origin/HEAD", nullable=False)
    builds_out_of_tree: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    build_dir_template: Mapped[str | None] = mapped_column(String, default="build", nullable=True)
    build_command_hint: Mapped[str | None] = mapped_column(String, nullable=True)
    max_build_parallelism: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    github_auth_mode: Mapped[str] = mapped_column(String, default="unknown", nullable=False)
    github_app_installation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    continuation_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    continuation_allowed_reasons: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    verifier_roles: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    max_continuation_revisions: Mapped[int] = mapped_column(
        Integer, default=6, nullable=False
    )
    max_continuation_failed_heads: Mapped[int] = mapped_column(
        Integer, default=8, nullable=False
    )
    max_failed_heads_per_revision: Mapped[int] = mapped_column(
        Integer, default=2, nullable=False
    )
    max_scope_paths: Mapped[int] = mapped_column(Integer, default=32, nullable=False)
    max_scope_commands: Mapped[int] = mapped_column(Integer, default=16, nullable=False)
    max_scope_amendments: Mapped[int] = mapped_column(Integer, default=3, server_default="3", nullable=False)
    max_scope_amendment_requests: Mapped[int] = mapped_column(Integer, default=8, server_default="8", nullable=False)
    max_amendment_added_paths: Mapped[int] = mapped_column(Integer, default=16, server_default="16", nullable=False)
    max_companion_paths: Mapped[int] = mapped_column(Integer, default=32, server_default="32", nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("preset_id", "repo_owner", "repo_name", name="uix_preset_repo_scope"),
    )


class GithubBacklogCoordination(Base):
    """Opt-in Leader coordination; separate from dispatch and approval authority."""

    __tablename__ = "github_backlog_coordination"

    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    issue_numbers: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    fallback_seconds: Mapped[int] = mapped_column(Integer, default=1800, nullable=False)
    max_daily_requests: Mapped[int] = mapped_column(Integer, default=12, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    policy_revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    assessment_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_assessment_token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    request_sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    requested_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    budget_day: Mapped[str | None] = mapped_column(String, nullable=True)
    daily_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    snapshot_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    snapshot_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    assessments: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    assessed_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assessed_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leader_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_assessed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)


class GithubOwnerFollowup(Base):
    """Notification obligation only; private authority and native evidence."""

    __tablename__ = "github_owner_followups"

    work_item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), primary_key=True
    )
    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    state: Mapped[str] = mapped_column(String, default="waiting", nullable=False)
    context: Mapped[dict] = mapped_column(JSON, nullable=False)
    last_action_hash: Mapped[str] = mapped_column(String, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    baseline_event: Mapped[str] = mapped_column(String, nullable=False)
    settlement_id: Mapped[str | None] = mapped_column(String, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notification_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)


class GithubWorkItem(Base):
    """A labeled GitHub issue the dispatch pipeline is tracking."""

    __tablename__ = "github_work_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    delivery_policy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    delivery_policy_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_number: Mapped[int] = mapped_column(Integer, nullable=False)
    issue_title: Mapped[str] = mapped_column(String, nullable=False)
    issue_url: Mapped[str] = mapped_column(String, nullable=False)
    github_updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    design_reference: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    design_reference_observed: Mapped[bool | None] = mapped_column(Boolean, default=False, server_default="0")
    issue_type: Mapped[str] = mapped_column(String, default="code", nullable=False)
    dispatch_status: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    attention_disposition: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    # A milestone return gets a new item while its predecessor remains addressable.
    milestone_replaced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pending_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    workspace_wait_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_difficulty: Mapped[str | None] = mapped_column(String, nullable=True)
    issue_difficulty_provenance: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    launch_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_launches.id", ondelete="SET NULL"), nullable=True
    )
    owner_slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    routing_method: Mapped[str | None] = mapped_column(String, nullable=True)
    handoff_state: Mapped[str | None] = mapped_column(String, nullable=True)
    handoff_target_slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    handoff_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approval_round_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    review_round_state: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    last_verified_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    verification_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    verification_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    merge_wait_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    merge_wait_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ack_received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_nudge_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retry_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    brief_delivery_nudge_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    brief_delivery_nudge_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    brief_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # "Started": the moment the first assignment Mail was committed. It is never cleared.
    first_brief_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The dispatch_attempt that v4.7 prepared. For that attempt, an empty first_brief_at is a fact.
    unstarted_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The dependency evaluation that holds the item. Empty: free, or not evaluated yet.
    dependency_hold: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # When the readings of the newest decision began, also of a free one.
    dependency_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ack_approver_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ack_evidence_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dispatch_nonce: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    ack_enforcement_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ack_approval_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dispatch_head_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_base_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    escalation_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    recovery_escalated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status_note: Mapped[str | None] = mapped_column(String, nullable=True)
    initial_paths_readiness: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    checks_unavailable_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    checks_unavailable_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    checks_unavailable_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    auto_merged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    active_scope_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attempt_phase: Mapped[str] = mapped_column(
        String, default="implementation", nullable=False
    )
    diagnostic_retry_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    diagnostic_last_verified_sha: Mapped[str | None] = mapped_column(
        String, nullable=True
    )
    continuation_nudged_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    continuation_activated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # Effort limit (#938): advisory elapsed working time against the approved estimate; it never expires work.
    effort_estimate_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effort_limit_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effort_elapsed_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    effort_last_tick_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    effort_extension_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    effort_extension_decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    effort_extension_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    # Generated summary comment (#940): one system-owned PR comment, edited by id. All nullable.
    summary_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    summary_comment_author: Mapped[str | None] = mapped_column(String, nullable=True)
    summary_published_digest: Mapped[str | None] = mapped_column(String, nullable=True)
    summary_published_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    summary_published_status: Mapped[str | None] = mapped_column(String, nullable=True)
    summary_published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    summary_publish_claim_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("uix_scope_issue_current", "scope_id", "issue_number", unique=True,
              sqlite_where=text("milestone_replaced_at IS NULL"), postgresql_where=text("milestone_replaced_at IS NULL")),
    )


class GithubMilestoneWait(Base):
    """A repository issue waiting for a team, projected onto a repository scope.

    A null title clears the wait while retaining its GitHub observation time.
    """

    __tablename__ = "github_milestone_waits"

    scope_id: Mapped[int] = mapped_column(
        ForeignKey("team_github_scopes.id", ondelete="CASCADE"), primary_key=True,
    )
    issue_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    milestone_title: Mapped[str | None] = mapped_column(String)
    github_updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    repository: Mapped[str | None] = mapped_column(String)


class CampaignBacklogReading(Base):
    """#2798: the last complete reading of a campaign's selection in one repository scope, for display only.

    ``campaign_key`` is the campaign id, or 0 for a team without a campaign record, so a finished campaign keeps its
    reading. ``observed_at`` belongs to ``issues``; ``attempted_at`` belongs to ``outcome`` and ``missing``.
    """

    __tablename__ = "campaign_backlog_readings"
    __table_args__ = (UniqueConstraint("scope_id", "campaign_key", name="uix_campaign_reading_scope_campaign"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), nullable=False,
    )
    campaign_key: Mapped[int] = mapped_column(Integer, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    issues: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    missing: Mapped[str | None] = mapped_column(Text, nullable=True)


class GithubIssueLinks(Base):
    """#2692: the "blocked by" links of one issue, as the reading job last read them. Display only: no start reads them.

    ``status`` and ``attempted_at`` belong to the last attempt. The other columns belong to ``read_at``, so a failed
    reading keeps the blockers that were known.
    """

    __tablename__ = "github_issue_links"

    repository: Mapped[str] = mapped_column(String, primary_key=True)  # "owner/name" in lower case
    issue_number: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # read, unread
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blockers: Mapped[list[dict]] = mapped_column(JSON, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DependencyDisplayDecision(Base):
    """#2693: what an unfinished issue waits for in one repository scope, for the pages. No start reads it.

    ``evaluation`` also has the ``base_ref`` of the scope for which it was made. ``observed_at`` is the start of the
    round that made it. The row with ``issue_number`` 0 is no decision: it holds the start of the newest stored round.
    """

    __tablename__ = "dependency_display_decisions"

    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), primary_key=True, autoincrement=False,
    )
    issue_number: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    evaluation: Mapped[dict] = mapped_column(JSON, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class GithubRepositoryName(Base):
    """GitHub's number for a repository name (#2688). The number stays when the repository gets another name.

    ``conflict``: the name had two numbers, so records under it can belong to either repository. That is final.
    """

    __tablename__ = "github_repository_names"

    name: Mapped[str] = mapped_column(String, primary_key=True)  # "owner/name" in lower case
    repository_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # None: GitHub does not show it
    conflict: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class GithubIssueClosure(Base):
    """Durable post-merge closure of one already-delivered work item."""

    __tablename__ = "github_issue_closures"

    work_item_id: Mapped[int] = mapped_column(
        ForeignKey("github_work_items.id", ondelete="CASCADE"), primary_key=True)
    repo_owner: Mapped[str] = mapped_column(String, nullable=False)
    repo_name: Mapped[str] = mapped_column(String, nullable=False)
    issue_number: Mapped[int] = mapped_column(Integer, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)


class GithubRequiredCheckWatch(Base):
    """Current-head observation and immutable first completion, never review authority."""

    __tablename__ = "github_required_check_watches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), index=True)
    dispatch_nonce: Mapped[str] = mapped_column(String, nullable=False)
    scope_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    owner_slot_id: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_digest: Mapped[str] = mapped_column(String, nullable=False)
    reviewer_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checks: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    completion_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    completion_checks: Mapped[list | None] = mapped_column(JSON, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (UniqueConstraint("work_item_id", "dispatch_nonce", "scope_revision", "head_sha",
                                      name="uix_required_check_head"),)


class GithubRequiredCheckRecipient(Base):
    """One durable mail and at most one external wake attempt per head/recipient."""

    __tablename__ = "github_required_check_recipients"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_required_check_watches.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(Integer, nullable=False)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wake_state: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    __table_args__ = (UniqueConstraint("watch_id", "member_id", name="uix_required_check_recipient"),)


class GithubTeamProgress(Base):
    """Semantic progress baseline; observation reads never renew its clock."""

    __tablename__ = "github_team_progress"
    preset_id: Mapped[int] = mapped_column(Integer, ForeignKey("agent_team_presets.id", ondelete="CASCADE"), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    last_progress_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    items: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class GithubDeliveryPolicyEvent(Base):
    """Operator changes to scope defaults or an attempt's effective policy."""

    __tablename__ = "github_delivery_policy_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), nullable=False, index=True)
    work_item_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    policy: Mapped[dict] = mapped_column(JSON, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    actor: Mapped[str] = mapped_column(String, default="operator", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class GithubCheckRunHistory(Base):
    """A completed check, classified by the delivery policy at first observation."""

    __tablename__ = "github_check_run_history"

    repository: Mapped[str] = mapped_column(String, primary_key=True)
    check_run_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    # Scalar attribution survives deletion of the scope or work item.
    scope_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pr_number: Mapped[int | None] = mapped_column(Integer)
    policy_revision: Mapped[int | None] = mapped_column(Integer)
    check_name: Mapped[str | None] = mapped_column(String)
    app_id: Mapped[int | None] = mapped_column(BigInteger)
    app_slug: Mapped[str | None] = mapped_column(String)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    conclusion: Mapped[str | None] = mapped_column(String)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    job_created_at: Mapped[datetime | None] = mapped_column(DateTime)
    run_attempt: Mapped[int | None] = mapped_column(Integer)
    workflow_run_id: Mapped[int | None] = mapped_column(BigInteger)
    workflow_name: Mapped[str | None] = mapped_column(String)
    workflow_path: Mapped[str | None] = mapped_column(String)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_github_check_run_history_head", "repository", "head_sha"),)


class GithubCommitStatusHistory(Base):
    """Append-only observations of a GitHub status event and its PR requirement."""

    __tablename__ = "github_commit_status_history"

    repository: Mapped[str] = mapped_column(String, primary_key=True)
    scope_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pr_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    head_sha: Mapped[str] = mapped_column(String, primary_key=True)
    status_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # A subsequent known classification has its own row and preserves the original observation.
    required_state: Mapped[str] = mapped_column(String, primary_key=True)
    context: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "required_state IN ('required', 'not_required', 'unknown')",
            name="ck_github_commit_status_history_required_state",
        ),
        Index("ix_github_commit_status_history_head", "repository", "head_sha"),
    )


class GithubMergeAttempt(Base):
    """#1310: one Synth City automatic-merge attempt, committed before the merge call's fences.

    ``attempted`` until its outcome is known: ``merged``, ``refused`` (the call failed, or a fence stopped it after the
    record) or ``uncertain`` (it may have reached GitHub). An attempt left ``attempted`` (a crash) reads as uncertain.
    Plain ids, so the history survives the work item's deletion. The repository and pull request identify the merge
    for every scope that observes it (V1 review 6074761059); the scope lifetime key keeps the audit trail.
    """

    __tablename__ = "github_merge_attempts"
    __table_args__ = (
        CheckConstraint("status IN ('attempted', 'merged', 'refused', 'uncertain')",
                        name="ck_github_merge_attempts_status"),
        Index("ix_github_merge_attempts_pull", "repository", "pr_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(Integer, nullable=False)
    scope_context_key: Mapped[str] = mapped_column(String, nullable=False)
    work_item_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # "owner/repo" as watched at attempt time, case-folded: GitHub names are case-insensitive.
    repository: Mapped[str] = mapped_column(String, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="attempted")
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GithubMergeAttemptCoverage(Base):
    """#1310: when merge-attempt recording began; a PR merged before it is unknown, never "outside"."""

    __tablename__ = "github_merge_attempt_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class GithubCheckRunHistoryCoverage(Base):
    """The installation's forward coverage boundary, independent of its first poll."""

    __tablename__ = "github_check_run_history_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class GithubRateLimitWindow(Base):
    """An exhausted installation-level rate-limit window as first observed."""

    __tablename__ = "github_rate_limit_windows"

    source: Mapped[str] = mapped_column(String, primary_key=True)
    # Extensions keep the first deadline as their logical window identity.
    window_reset_at: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    reset_at: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_github_rate_limit_windows_reset", "reset_at"),)


class GithubRateLimitHistoryCoverage(Base):
    """The first installation time of the rate-limit recorder."""

    __tablename__ = "github_rate_limit_history_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class GithubRateLimitHistoryGap(Base):
    """An unknown interval, or an open guard for a running recorder."""

    __tablename__ = "github_rate_limit_history_gaps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)


class GithubMaintenanceEvent(Base):
    """An operator reports a maintenance outcome without granting execution authority."""

    __tablename__ = "github_maintenance_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    work_item_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), index=True)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    request_sha256: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class GithubAcceptedSourceImport(Base):
    """Exact accepted file identities; never an owner edit permission."""

    __tablename__ = "github_accepted_source_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    # Historical identities survive source item/revision deletion. Immutable
    # context hashes prevent a reused integer ID from granting import authority.
    work_item_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    scope_revision_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    context_sha256: Mapped[str] = mapped_column(String, nullable=False)
    request_sha256: Mapped[str] = mapped_column(String, nullable=False)
    accepted_repository: Mapped[str] = mapped_column(String, nullable=False)
    accepted_pull_number: Mapped[int] = mapped_column(Integer, nullable=False)
    accepted_source_sha: Mapped[str] = mapped_column(String, nullable=False)
    accepted_merge_sha: Mapped[str] = mapped_column(String, nullable=False)
    observed_head_sha: Mapped[str] = mapped_column(String, nullable=False)
    path_snapshots: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GithubOwnerObservationPause(Base):
    """A bounded observation wait and an operator recovery of unchanged authority."""

    __tablename__ = "github_owner_observation_pauses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), index=True)
    wait_key: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    authority_sha256: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="waiting", nullable=False)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resume_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resume_context_key: Mapped[str | None] = mapped_column(String, nullable=True)
    operator_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    notice_status: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class GithubWorkspace(Base):
    """A checkout a dispatched work item may exclusively occupy."""

    __tablename__ = "github_workspaces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"),
        index=True, nullable=False,
    )
    path: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, default="worktree", nullable=False)
    dispatchable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    leased_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("github_work_items.id", ondelete="SET NULL"), nullable=True
    )
    leased_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String, nullable=True)
    push_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    leased_owner_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leased_owner_proc_start: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_last_owner_contact_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_release_reminded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_release_reminder_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    lease_release_reminder_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    provision_error: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("path", name="uix_workspace_path"),
        UniqueConstraint("leased_item_id", name="uix_workspace_leased_item"),
    )


class AgentPaneBinding(Base):
    """Which tmux pane a launched slot physically occupies.

    Written by the launcher at launch time and committed on its own, ahead of
    the slot loop's single commit, because the pane it describes can register
    with Agent Mail before that loop finishes. A binding that is not visible
    yet is indistinguishable from a pane that was never launched.
    """

    __tablename__ = "agent_pane_bindings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pane_pid: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    pane_proc_start: Mapped[str] = mapped_column(String, nullable=False)
    slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    preset_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="SET NULL"), nullable=True
    )
    tmux_target: Mapped[str | None] = mapped_column(String, nullable=True)
    waiting_input_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    waiting_input_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    waiting_input_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    waiting_input_notice_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_messages.id", ondelete="SET NULL"), nullable=True
    )
    # OpenCode wait fence (#732): the highest plugin generation (epoch ms) seen for this pane, kept
    # after a clear, and whether the current wait's report order could not be proven.
    opencode_wait_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    opencode_wait_uncertain: Mapped[bool | None] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("pane_pid", "pane_proc_start", name="uix_pane_binding"),
    )


class BridgeSessionAttachment(Base):
    """Image attachment uploaded for an Agent Bridge or managed Supervisor session."""

    __tablename__ = "bridge_session_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target: Mapped[str] = mapped_column(String, index=True, nullable=False)
    supervisor_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("supervisor_sessions.id"), index=True, nullable=True,
    )
    session_name: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    original_filename: Mapped[str | None] = mapped_column(String, nullable=True)
    mime_type: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String, index=True, nullable=False)
    storage_path: Mapped[str] = mapped_column(String, nullable=False)
    agent_path: Mapped[str] = mapped_column(String, nullable=False)
    prompt_text: Mapped[str] = mapped_column(String, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MailTeamMember(Base):
    """Durable Agent Mail routable participant, grouped by repository."""

    __tablename__ = "mail_team_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identity_key: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    repo_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    repo_path: Mapped[str] = mapped_column(String, nullable=False)
    repo_name: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    participant_kind: Mapped[str] = mapped_column(String, default="repo", nullable=False)
    team_preset_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="SET NULL"), nullable=True
    )
    team_slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    charter: Mapped[str | None] = mapped_column(String, nullable=True)
    last_inbox_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class MailAgentSession(Base):
    """Ephemeral agent session attached to a durable team member."""

    __tablename__ = "mail_agent_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("mail_team_members.id", ondelete="CASCADE"), index=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String, default="unknown", nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    session_key: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    cwd: Mapped[str | None] = mapped_column(String, nullable=True)
    tmux_target: Mapped[str | None] = mapped_column(String, nullable=True)
    pane_id: Mapped[str | None] = mapped_column(String, nullable=True)
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    team_preset_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="SET NULL"), nullable=True
    )
    team_slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True
    )
    capability_token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    bound_pane_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bound_pane_proc_start: Mapped[str | None] = mapped_column(String, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The digest of the Mail tool names this session started with (#960); display only.
    tool_catalog: Mapped[str | None] = mapped_column(String, nullable=True)
    wake_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mailbox_status: Mapped[str] = mapped_column(String, default="connected", nullable=False)
    activity: Mapped[str | None] = mapped_column(String, nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class MailPaneLifecycle(Base):
    __tablename__ = "mail_pane_lifecycles"

    pane_pid: Mapped[int] = mapped_column(Integer, primary_key=True)
    pane_proc_start: Mapped[str] = mapped_column(String, primary_key=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MailWakeAttempt(Base):
    """Redacted record of an attempted Agent Mail terminal wake."""

    __tablename__ = "mail_wake_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    actor_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String, nullable=False)
    target_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_pane_id: Mapped[str | None] = mapped_column(String, nullable=True)
    unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pending_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    result: Mapped[str] = mapped_column(String, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    # #2725: when a second Enter submitted the wake text that had stayed in the input line.
    resubmitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MailExternalActor(Base):
    """Durable identity for a local external Agent Mail orchestrator."""

    __tablename__ = "mail_external_actors"
    __table_args__ = (
        Index("ix_mail_external_actors_browser_pool", "browser_user_id", "browser_admission",
              "revoked_at", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_key: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, default="external_tool", nullable=False)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    token_hash: Mapped[str] = mapped_column(String, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String, nullable=True)
    was_bound_as_supervisor: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    browser_user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id", ondelete="SET NULL"))
    browser_admission: Mapped[int | None] = mapped_column(Integer)
    # The session that made the token (v4.7). A row from v4.6 has none.
    browser_session_id: Mapped[int | None] = mapped_column(Integer)
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("factory_users.id", ondelete="SET NULL"), index=True,
    )


class FactorySupervisorBinding(Base):
    """The factory-wide Supervisor registration."""

    __tablename__ = "factory_supervisor_binding"
    __table_args__ = (CheckConstraint("id = 1", name="ck_factory_supervisor_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("mail_external_actors.id", ondelete="SET NULL"))
    binding_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    bound_at: Mapped[datetime | None] = mapped_column(DateTime)
    bound_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id", ondelete="SET NULL"))


class FactoryMaintainer(Base):
    """Who maintains this factory (v4.8). Ended rows stay as history; at most one row has not ended."""

    __tablename__ = "factory_maintainers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id", ondelete="SET NULL"))
    token_issued_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id", ondelete="SET NULL"))


# Every row of this index has the same value, so a second row that has not ended is refused.
Index(
    "uix_factory_maintainers_active", FactoryMaintainer.ended_at.is_(None), unique=True,
    sqlite_where=FactoryMaintainer.ended_at.is_(None), postgresql_where=FactoryMaintainer.ended_at.is_(None),
)


class MaintainerMessage(Base):
    """A message between a maintainer and the Supervisor of a team (v4.8). v4.7 does not know this table."""

    __tablename__ = "maintainer_messages"
    __table_args__ = (
        UniqueConstraint("maintainer_id", "preset_id", "direction", "idempotency_key"),
        Index("ix_maintainer_messages_recent", "preset_id", "direction", "created_at"),
        {"sqlite_autoincrement": True},  # no number twice, or a late "read" would reach a newer message
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # The database deletes them with the team, also when v4.7 deletes it.
    preset_id: Mapped[int] = mapped_column(ForeignKey("agent_team_presets.id", ondelete="CASCADE"), nullable=False)
    maintainer_id: Mapped[int] = mapped_column(ForeignKey("factory_maintainers.id"), nullable=False)
    direction: Mapped[str] = mapped_column(String, nullable=False)  # to_supervisor, to_maintainer
    text: Mapped[str] = mapped_column(Text, nullable=False)  # as it was sent, without the factory's first line
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)
    urgent: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    rate_limited_until: Mapped[datetime | None] = mapped_column(DateTime)


class FactoryInstance(Base):
    """Persist the UUID used to recognize this factory across controller restarts."""

    __tablename__ = "factory_instance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    instance_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)


class HostPolicyOverride(Base):
    """Only values explicitly set by an admin; other settings inherit configuration."""

    __tablename__ = "host_monitoring_policy"

    factory_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    values: Mapped[dict] = mapped_column(JSON, nullable=False)


class HostReading(Base):
    """A sample from a disk or another host signal. Times are stored in UTC."""

    __tablename__ = "host_monitoring_readings"
    __table_args__ = (Index("ix_host_monitoring_readings_factory_time", "factory_id", "observed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    factory_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    source_key: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    values: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class HostMailCountWatermark(Base):
    """Last committed Mail count report for one stream, independent of reading retention."""

    __tablename__ = "host_monitoring_mail_count_watermarks"

    factory_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    stream: Mapped[str] = mapped_column(String(32), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)


class HostLevel(Base):
    """Current level and its start time for one condition on one source.

    Each start of a level has its own random ``start_id``. Members can see it, so it must not tell the source.
    """

    __tablename__ = "host_monitoring_levels"

    factory_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    source_key: Mapped[str] = mapped_column(String, primary_key=True)
    reason: Mapped[str] = mapped_column(String, primary_key=True)
    level: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    start_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True, default=uuid4)


class HostHold(Base):
    """An active hold for one factory, disk and condition."""

    __tablename__ = "host_monitoring_holds"

    factory_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    disk_key: Mapped[str] = mapped_column(String, primary_key=True)
    reason: Mapped[str] = mapped_column(String, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_read_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class HostHoldException(Base):
    """An exception to one hold, with a durable identity for audit events."""

    __tablename__ = "host_monitoring_exceptions"
    __table_args__ = (UniqueConstraint("factory_id", "disk_key", "reason"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    disk_key: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class HostGap(Base):
    """A recorded outage interval, with boot IDs when the host provides them."""

    __tablename__ = "host_monitoring_gaps"
    __table_args__ = (Index("ix_host_monitoring_gaps_factory_time", "factory_id", "ended_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    factory_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    previous_boot_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    boot_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    # True when the start comes from a reading taken just before the gap. Only then can the gap give time (#3450).
    start_proven: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class HostGapTeam(Base):
    """A team after a restart of the computer: it is away until all its agents that are needed answer again."""

    __tablename__ = "host_monitoring_gap_teams"

    gap_id: Mapped[int] = mapped_column(ForeignKey("host_monitoring_gaps.id", ondelete="CASCADE"), primary_key=True)
    preset_id: Mapped[int] = mapped_column(ForeignKey("agent_team_presets.id", ondelete="CASCADE"), primary_key=True)
    # The counter of host_time_away.py at the end of the gap. It grows during sleep too, and nobody can set it.
    elapsed: Mapped[float] = mapped_column(Float, nullable=False)
    # The last inbox read of each member and the last sign of each Mail session at the restart. Empty after the start.
    seen: Mapped[dict] = mapped_column(JSON, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The result of the check after 24 hours: "sent" or "not_needed".
    reminder: Mapped[str | None] = mapped_column(String, nullable=True)


class FactoryUser(Base):
    """A factory user and their installation-wide role."""

    __tablename__ = "factory_users"
    __table_args__ = (CheckConstraint("role IN ('admin', 'member')", name="ck_factory_users_role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    github_login: Mapped[str | None] = mapped_column(String, nullable=True)
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    github_avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)
    is_bootstrap: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_signed_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    browser_actor_admission: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)


FACTORY_BOOTSTRAP_INDEX = Index(
    "uix_factory_users_bootstrap", FactoryUser.is_bootstrap, unique=True,
    sqlite_where=FactoryUser.is_bootstrap.is_(True), postgresql_where=FactoryUser.is_bootstrap.is_(True),
)

Index("uix_factory_users_github_user_id", FactoryUser.github_user_id, unique=True)
Index(
    "uix_factory_users_active_login", func.lower(FactoryUser.github_login), unique=True,
    sqlite_where=FactoryUser.removed_at.is_(None), postgresql_where=FactoryUser.removed_at.is_(None),
)


USER_SESSION_CLIENT_CHECK = "client IN ('browser', 'device', 'mobile')"


class UserSession(Base):
    """A revocable user credential stored by token digest."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        CheckConstraint(USER_SESSION_CLIENT_CHECK, name="ck_user_sessions_client"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("factory_users.id", ondelete="CASCADE"), index=True)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    client: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_used_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    user_agent: Mapped[str | None] = mapped_column(String(200))
    sign_in_method: Mapped[str] = mapped_column(String, default="github", server_default="github", nullable=False)
    remembered: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    # #2731: the owner of this phone agreed at sign-in that it may control their own Supervisor.
    supervisor_control: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)


class SigninAttempt(Base):
    """A short-lived GitHub device authorization keyed by a handle digest."""

    __tablename__ = "signin_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    handle_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    flow: Mapped[str] = mapped_column(String)
    device_code: Mapped[str | None] = mapped_column(String)
    interval_seconds: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime)
    supervisor_control: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)


class TeamDirector(Base):
    """A user's Director assignment for one team."""

    __tablename__ = "team_directors"

    preset_id: Mapped[int] = mapped_column(ForeignKey("agent_team_presets.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("factory_users.id"), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    added_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id"), nullable=True)


class InstallationAcknowledgement(Base):
    """#2073 (IH-4b, plan H3): one Director's acknowledgement of a readiness warning for one scope.

    It holds while the check's fingerprint is unchanged and lapses when it changes. The actor's credential and label
    are kept as they were, so a later removal of the user never makes the row read as the emergency key.
    """

    __tablename__ = "installation_acknowledgements"
    __table_args__ = (Index("ix_installation_acknowledgements_scope_code", "scope_id", "code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[int] = mapped_column(ForeignKey("team_github_scopes.id", ondelete="CASCADE"), nullable=False)
    code: Mapped[str] = mapped_column(String, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    actor_kind: Mapped[str] = mapped_column(String, nullable=False)
    actor_credential: Mapped[str] = mapped_column(String, nullable=False)
    actor_label: Mapped[str] = mapped_column(String, nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("factory_users.id", ondelete="SET NULL"), nullable=True,
    )
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class SupervisorSession(Base):
    """Controller record for a managed Supervisor's own tmux session."""

    __tablename__ = "supervisor_sessions"
    __table_args__ = (
        Index(
            "uix_supervisor_session_active_actor", "actor_id", unique=True,
            sqlite_where=text("ended_at IS NULL"), postgresql_where=text("ended_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("mail_external_actors.id"))
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("factory_users.id"), index=True)
    preset_id: Mapped[int] = mapped_column(ForeignKey("agent_team_presets.id"))
    scope_id: Mapped[int] = mapped_column(ForeignKey("team_github_scopes.id"))
    provider: Mapped[str] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    effort: Mapped[str | None] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, default="starting")
    tmux_session: Mapped[str | None] = mapped_column(String)
    pane_id: Mapped[str | None] = mapped_column(String)
    pane_pid: Mapped[int | None] = mapped_column(Integer)
    pane_proc_start: Mapped[str | None] = mapped_column(String)
    boot_id: Mapped[str | None] = mapped_column(String)
    checkout_path: Mapped[str | None] = mapped_column(String)
    harness_session_id: Mapped[str | None] = mapped_column(String)
    launch_mode: Mapped[str] = mapped_column(String, default="plain")
    waiting_input_reason: Mapped[str | None] = mapped_column(String)
    waiting_input_since: Mapped[datetime | None] = mapped_column(DateTime)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    end_reason: Mapped[str | None] = mapped_column(String)
    # The chat rules this session was started with (v4.7). None means no chat.
    chat_revision: Mapped[int | None] = mapped_column(Integer)
    # How this session asks for permission (v4.7). None is a session from before v4.7: it asks.
    permission_mode: Mapped[str | None] = mapped_column(String)
    # The admin who began to stop another person's Supervisor (v4.8). The reconciler can finish that stop.
    stopped_by_admin_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id"))


class SupervisorWriterReservation(Base):
    """Who may type into a Supervisor's pane right now. One live row per session; never a token or console text."""

    __tablename__ = "supervisor_writer_reservations"
    __table_args__ = (
        Index(
            "uix_supervisor_writer_live", "supervisor_session_id", unique=True,
            sqlite_where=text("released_at IS NULL"), postgresql_where=text("released_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    supervisor_session_id: Mapped[int] = mapped_column(ForeignKey("supervisor_sessions.id"), index=True)
    holder_kind: Mapped[str] = mapped_column(String)
    # A connection or request id chosen by the controller.
    holder_ref: Mapped[str] = mapped_column(String)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("factory_users.id"))
    acquired_at: Mapped[datetime] = mapped_column(DateTime)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)
    release_reason: Mapped[str | None] = mapped_column(String)


# The conversation route (v4.7, #2739). These tables have no CHECK constraints: PostgreSQL can print the whole refused
# row, with the chat text, in its error. All times are UTC. ``created_at`` is set once by the controller.
class ConversationLink(Base):
    """One private chat of a user, tied to their Supervisor. The actor stays the same when its session restarts."""

    __tablename__ = "conversation_links"
    __table_args__ = (
        Index("uix_conversation_links_live_chat", "channel", "account_key", "chat_key", unique=True,
              sqlite_where=text("removed_at IS NULL"), postgresql_where=text("removed_at IS NULL")),
        Index("uix_conversation_links_unprompted", "actor_id", unique=True,
              sqlite_where=text("receives_unprompted AND removed_at IS NULL"),
              postgresql_where=text("receives_unprompted AND removed_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String)  # slack, whatsapp
    account_key: Mapped[str] = mapped_column(String)
    chat_key: Mapped[str] = mapped_column(String)
    sender_key: Mapped[str] = mapped_column(String)
    sender_alt_key: Mapped[str | None] = mapped_column(String)
    actor_id: Mapped[int] = mapped_column(ForeignKey("mail_external_actors.id"))
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("factory_users.id"))
    conversation_id: Mapped[UUID] = mapped_column(Uuid)
    receives_unprompted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    linked_at: Mapped[datetime] = mapped_column(DateTime)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime)
    removed_reason: Mapped[str | None] = mapped_column(String)


class ConversationLinkCode(Base):
    """A one-time code that links a chat, stored by digest."""

    __tablename__ = "conversation_link_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    channel: Mapped[str] = mapped_column(String)
    actor_id: Mapped[int] = mapped_column(ForeignKey("mail_external_actors.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("factory_users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime)


class ConversationMessage(Base):
    """One message of the owner, the Supervisor or the factory. ``id`` is the order of receipt, ``seq`` is not."""

    __tablename__ = "conversation_messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "seq"),
        UniqueConstraint("channel", "account_key", "chat_key", "external_message_id"),
        UniqueConstraint("actor_id", "idempotency_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    format_version: Mapped[int] = mapped_column(Integer, default=1)
    link_id: Mapped[int] = mapped_column(ForeignKey("conversation_links.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("mail_external_actors.id"))
    conversation_id: Mapped[UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(Integer)
    direction: Mapped[str] = mapped_column(String)  # in, out
    speaker: Mapped[str] = mapped_column(String)  # owner, supervisor, factory
    # in: text, link_code; out: progress, final, confirmation_request, unprompted, notice
    kind: Mapped[str] = mapped_column(String)
    content_kind: Mapped[str] = mapped_column(String, default="text")  # text, file, voice, other
    entry_method: Mapped[str] = mapped_column(String, default="unknown")  # typed, voice, unknown
    channel: Mapped[str] = mapped_column(String)
    account_key: Mapped[str] = mapped_column(String)
    chat_key: Mapped[str] = mapped_column(String)
    external_message_id: Mapped[str | None] = mapped_column(String)
    thread_id: Mapped[str | None] = mapped_column(String)  # the channel's id of the thread's first message
    reference: Mapped[str] = mapped_column(String(6), unique=True)
    # A reply can be younger than its message. The clean-up after 30 days deletes the message first.
    in_reply_to_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation_messages.id", ondelete="SET NULL"), index=True)
    body: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String)
    request_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)  # the channel's time
    received_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    state: Mapped[str] = mapped_column(String)
    state_reason: Mapped[str | None] = mapped_column(String)
    state_changed_at: Mapped[datetime] = mapped_column(DateTime)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_reason: Mapped[str | None] = mapped_column(String)
    notified_reasons: Mapped[list] = mapped_column(JSON, default=list)
    waiting_notices: Mapped[int] = mapped_column(Integer, default=0)
    forwarded: Mapped[bool] = mapped_column(Boolean, default=False)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    delivered_session_id: Mapped[int | None] = mapped_column(ForeignKey("supervisor_sessions.id"))
    media_ref: Mapped[str | None] = mapped_column(String)
    transcription_confidence: Mapped[float | None] = mapped_column(Float)


class ConversationPart(Base):
    """One piece of a reply, as positions in its body. The text is not stored twice."""

    __tablename__ = "conversation_parts"
    __table_args__ = (UniqueConstraint("message_id", "part_no"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("conversation_messages.id"))
    part_no: Mapped[int] = mapped_column(Integer)
    start: Mapped[int] = mapped_column(Integer)
    end: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String)  # waiting, sending, sent, failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    lease_id: Mapped[str | None] = mapped_column(String)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    external_message_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    failure_code: Mapped[str | None] = mapped_column(String)


class ConversationImage(Base):
    """One image or file of a message. It is in its ``image_folder``, and its row goes with the message or the part.

    Never a file name, an address or a token of the chat service.
    """

    __tablename__ = "conversation_images"
    __table_args__ = (
        UniqueConstraint("message_id", "position"),
        CheckConstraint("state <> 'ready' OR (file_name IS NOT NULL AND mime_type IS NOT NULL "
                        "AND size_bytes IS NOT NULL AND sha256 IS NOT NULL)", name="ck_conversation_images_ready"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("conversation_messages.id", ondelete="CASCADE"))
    # Only for an image to the owner
    part_id: Mapped[int | None] = mapped_column(ForeignKey("conversation_parts.id", ondelete="CASCADE"), unique=True)
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String)  # waiting, ready, failed
    external_file_id: Mapped[str | None] = mapped_column(String)
    mime_type: Mapped[str | None] = mapped_column(String)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    file_name: Mapped[str | None] = mapped_column(String)  # made by the factory
    created_at: Mapped[datetime] = mapped_column(DateTime)


class ConversationConfirmation(Base):
    """An action that the Supervisor asked the owner to confirm."""

    __tablename__ = "conversation_confirmations"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("conversation_messages.id"), unique=True)
    state: Mapped[str] = mapped_column(String)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    fully_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    answer_message_id: Mapped[int | None] = mapped_column(ForeignKey("conversation_messages.id"), unique=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    claimed_session_id: Mapped[int | None] = mapped_column(ForeignKey("supervisor_sessions.id"))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_reason: Mapped[str | None] = mapped_column(String)


class ManagedSupervisorRun(Base):
    """Reservation survives process loss. Only a proven exit clears ended_at's unique slot."""

    __tablename__ = "managed_supervisor_runs"
    __table_args__ = (
        Index("uix_managed_supervisor_active_actor", "actor_id", unique=True,
              sqlite_where=text("ended_at IS NULL"), postgresql_where=text("ended_at IS NULL")),
    )
    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    request_key: Mapped[str] = mapped_column(String, unique=True)
    actor_id: Mapped[int] = mapped_column(Integer)
    # Reviewed team lifetimes and launch settings, never command lines or credentials.
    specification: Mapped[dict] = mapped_column(JSON)
    unit: Mapped[str] = mapped_column(String, unique=True)
    state: Mapped[str] = mapped_column(String)
    boot_id: Mapped[str | None] = mapped_column(String)
    pid: Mapped[int | None] = mapped_column(Integer)
    start_ticks: Mapped[int | None] = mapped_column(BigInteger)
    native_session_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    exit_code: Mapped[int | None] = mapped_column(Integer)


class SupervisorReportGrant(Base):
    """Only a verifier; never an operator, session-slot or external Mail credential."""

    __tablename__ = "supervisor_report_grants"
    run_id: Mapped[str] = mapped_column(ForeignKey("managed_supervisor_runs.run_id"), primary_key=True)
    digest: Mapped[str] = mapped_column(String, unique=True)
    # Actor verifier at issuance; compare during the check-in write to fence rotation.
    actor_generation: Mapped[str] = mapped_column(String)


class SupervisorRunEvent(Base):
    __tablename__ = "supervisor_run_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("managed_supervisor_runs.run_id"), index=True)
    event: Mapped[str] = mapped_column(String)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class MailMessage(Base):
    """Agent Mail message with request lifecycle state where applicable."""

    __tablename__ = "mail_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_root_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_messages.id", ondelete="CASCADE"), index=True, nullable=True
    )
    kind: Mapped[str] = mapped_column(String, default="message", nullable=False, index=True)
    sender_member_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_team_members.id", ondelete="SET NULL"), nullable=True
    )
    sender_actor_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_external_actors.id", ondelete="SET NULL"), nullable=True
    )
    # New ORM notices come from Albiex Synth City. The migration leaves historical rows null.
    sender_type: Mapped[str | None] = mapped_column(String, default="system", nullable=True)
    approval_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decision: Mapped[str | None] = mapped_column(String, nullable=True)
    audience_type: Mapped[str | None] = mapped_column(String, nullable=True)
    audience_id: Mapped[str | None] = mapped_column(String, nullable=True)
    recipient_member_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("mail_team_members.id", ondelete="CASCADE"), index=True, nullable=True
    )
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    body_markdown: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_status: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    delivery_key: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False, index=True
    )

    __table_args__ = (
        Index(
            "ix_mail_messages_delivery_key",
            "delivery_key",
            unique=True,
            sqlite_where=text("delivery_key IS NOT NULL"),
            postgresql_where=text("delivery_key IS NOT NULL"),
        ),
    )

    @classmethod
    def indexed_payload_key(cls, key: str):
        """Render a fixed JSON path so SQLite can match its expression index."""
        return cls.payload[literal(key, type_=JSON.JSONStrIndexType(), literal_execute=True)]


class MailReceipt(Base):
    """Per-recipient read/ack state for a message."""

    __tablename__ = "mail_receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("mail_messages.id", ondelete="CASCADE"), index=True, nullable=False
    )
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("mail_team_members.id", ondelete="CASCADE"), index=True, nullable=False
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("message_id", "member_id", name="uix_mail_receipt_message_member"),
    )


class GithubPlanRefusal(Base):
    """Bounded history of initial plans refused by the scope's plan limit."""

    __tablename__ = "github_plan_refusals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(ForeignKey("github_work_items.id", ondelete="CASCADE"))
    dispatch_nonce: Mapped[str] = mapped_column(String)
    estimate_minutes: Mapped[float]
    limit_minutes: Mapped[int]
    code: Mapped[str] = mapped_column(String)
    split_suggestion: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    cleared: Mapped[bool] = mapped_column(Boolean, default=False)

    __table_args__ = (Index("ix_github_plan_refusals_attempt", "work_item_id", "dispatch_nonce", "id"),)


class GithubApprovalRequest(Base):
    """Normalized authority for a GitHub work-item approval request."""

    __tablename__ = "github_approval_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("github_work_items.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    request_kind: Mapped[str] = mapped_column(String, nullable=False)
    dispatch_nonce: Mapped[str] = mapped_column(String, nullable=False)
    approval_round: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_member_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("mail_team_members.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    leader_member_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("mail_team_members.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    request_message_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("mail_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    decision_message_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("mail_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    scope_revision_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("github_attempt_scope_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    request_fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    leader_ack_reminded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    leader_activity_extended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index(
            "uix_github_approval_requests_pending_work_item",
            "work_item_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )


class GithubAttemptScopeRevision(Base):
    """Immutable proposed authority plus lifecycle state for one attempt revision."""

    __tablename__ = "github_attempt_scope_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("github_work_items.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    dispatch_nonce: Mapped[str] = mapped_column(String, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_slot_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("agent_team_slots.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_member_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("mail_team_members.id", ondelete="CASCADE"),
        nullable=False,
    )
    origin_kind: Mapped[str] = mapped_column(String, default="continuation", server_default="continuation", nullable=False)
    amendment_base_paths: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    amendment_added_paths: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    previous_scope_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    previous_initial_ack_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    initial_ack_restored: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    phase: Mapped[str] = mapped_column(String, nullable=False)
    execution_target: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_paths: Mapped[list] = mapped_column(JSON, nullable=False)
    allowed_actions: Mapped[list] = mapped_column(JSON, nullable=False)
    allowed_commands: Mapped[list] = mapped_column(JSON, nullable=False)
    prohibited_actions: Mapped[list] = mapped_column(JSON, nullable=False)
    tool_fallbacks: Mapped[dict] = mapped_column(JSON, nullable=False)
    baseline_head_sha: Mapped[str] = mapped_column(String, nullable=False)
    baseline_tree_sha: Mapped[str] = mapped_column(String, nullable=False)
    originating_escalation_reason: Mapped[str] = mapped_column(String, nullable=False)
    expected_workspace_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("github_workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    expected_lease_token_hash: Mapped[str] = mapped_column(String, nullable=False)
    max_failed_heads: Mapped[int] = mapped_column(Integer, nullable=False)
    failed_head_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_failed_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="proposed", nullable=False)
    recovery_checkpoint_stage: Mapped[str | None] = mapped_column(String, nullable=True)
    approval_request_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("github_approval_requests.id", ondelete="SET NULL"),
        nullable=True,
    )
    delivery_message_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("mail_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_delivery_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivery_attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_ack_nudge_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    submitted_head_sha: Mapped[str | None] = mapped_column(String, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "work_item_id",
            "dispatch_nonce",
            "revision",
            name="uix_github_attempt_scope_revision",
        ),
    )


class GithubReviewCauseColumns:
    cause: Mapped[str | None] = mapped_column(String(120), nullable=True)
    cause_options: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    corrected_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    regression_test: Mapped[str | None] = mapped_column(String(400), nullable=True)


class GithubRevisionReview(GithubReviewCauseColumns, Base):
    """Authenticated revision verdict bound to its watched PR head."""

    __tablename__ = "github_revision_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), index=True)
    revision_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_attempt_scope_revisions.id", ondelete="CASCADE"))
    watch_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_required_check_watches.id", ondelete="CASCADE"))
    dispatch_nonce: Mapped[str] = mapped_column(String, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    reviewer_member_id: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_lease_token_hash: Mapped[str] = mapped_column(String, nullable=False)
    verdict: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_url: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    settled_by_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    settlement_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class GithubHeadReview(GithubReviewCauseColumns, Base):
    """Authenticated reviewer verdict bound to one PR head; the auto-merge gate reads it.

    A newer fact supersedes older ones of the same kind for that work item, nonce, PR and head.
    """

    __tablename__ = "github_head_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    work_item_id: Mapped[int] = mapped_column(Integer, ForeignKey("github_work_items.id", ondelete="CASCADE"), index=True)
    dispatch_nonce: Mapped[str] = mapped_column(String, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    scope_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    reviewer_member_id: Mapped[int] = mapped_column(Integer, nullable=False)
    review_kind: Mapped[str] = mapped_column(String, default="general", server_default="general", nullable=False)
    verdict: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_url: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class FactoryContextKey(Base):
    """Immutable context key allocation for audit history.

    A context key belongs to one resource lifetime. Deleting the live team,
    scope or work item retires its active key (SQLite trigger), so a reused
    numeric ID allocates a new key and old events stay with the old key. A
    retired key survives as the address of the retained history.
    """

    __tablename__ = "factory_context_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_kind: Mapped[str] = mapped_column(String, nullable=False)
    numeric_id: Mapped[int] = mapped_column(Integer, nullable=False)
    context_key: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    # R01: set when the live resource is deleted; NULL for the active lifetime.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Campaign(Base):
    """#1242: a team's campaign across every repository it watches (design §2).

    Bound to the team's lifetime key, so a reused preset id never inherits an old campaign. The selector is
    ``label:<name>`` or ``milestone:<title>``, matched in each repository. At most one active or finishing campaign
    per team lifetime. Membership is read live; it is not stored.
    """

    __tablename__ = "campaigns"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'finishing', 'finished')", name="ck_campaigns_status"),
        Index("uix_campaigns_team_open", "team_context_key", unique=True,
              sqlite_where=text("status IN ('active', 'finishing')"),
              postgresql_where=text("status IN ('active', 'finishing')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    team_context_key: Mapped[str] = mapped_column(String, nullable=False, index=True)
    preset_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    selector: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The recorded actor reference of whoever finished it (an operator key proves no person).
    finished_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class CampaignDesignReview(Base):
    """Review of one delivered generation of a campaign feature."""

    __tablename__ = "campaign_design_reviews"
    __table_args__ = (
        UniqueConstraint("campaign_id", "scope_context_key", "feature_digest", name="uq_campaign_design_generation"),
        CheckConstraint("verdict IN ('matches', 'differs', 'missing')", name="ck_campaign_design_verdict"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), index=True)
    scope_id: Mapped[int] = mapped_column(Integer, index=True)
    scope_context_key: Mapped[str] = mapped_column(String)
    repo_owner: Mapped[str] = mapped_column(String)
    repo_name: Mapped[str] = mapped_column(String)
    source_issue_number: Mapped[int] = mapped_column(Integer)
    feature_digest: Mapped[str] = mapped_column(String)
    reference: Mapped[dict] = mapped_column(JSON)
    deliveries: Mapped[list[dict]] = mapped_column(JSON)
    integration_ref: Mapped[str] = mapped_column(String)
    preview: Mapped[dict] = mapped_column(JSON)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    verdict: Mapped[str | None] = mapped_column(String)
    reviewed_head_sha: Mapped[str | None] = mapped_column(String)
    reviewer_member_id: Mapped[int | None] = mapped_column(Integer)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    run_notes: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list[dict] | None] = mapped_column(JSON)


class CampaignDesignDeliveryAcceptance(Base):
    """The Director's decision for one undelivered campaign feature generation."""

    __tablename__ = "campaign_design_delivery_acceptances"

    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True)
    scope_context_key: Mapped[str] = mapped_column(String, primary_key=True)
    feature_digest: Mapped[str] = mapped_column(String, primary_key=True)
    accepted_at: Mapped[datetime] = mapped_column(DateTime)
    accepted_by: Mapped[str] = mapped_column(String)
    reason: Mapped[str] = mapped_column(Text)


class CampaignDesignFinding(Base):
    """An element that differs from the reference, with its follow-up or acceptance."""

    __tablename__ = "campaign_design_findings"
    __table_args__ = (
        UniqueConstraint("review_id", "position", name="uq_campaign_design_finding_position"),
        CheckConstraint("kind IN ('differs', 'missing')", name="ck_campaign_design_finding_kind"),
        CheckConstraint("publication IN ('pending', 'uncertain', 'linked')", name="ck_campaign_design_publication"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("campaign_design_reviews.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    element: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    severity: Mapped[str] = mapped_column(String)
    detail: Mapped[str] = mapped_column(Text)
    marker: Mapped[str] = mapped_column(String, unique=True)
    publication: Mapped[str] = mapped_column(String, default="pending")
    publication_destination: Mapped[dict | None] = mapped_column(JSON)
    followup_issue_number: Mapped[int | None] = mapped_column(Integer)
    followup_issue_url: Mapped[str | None] = mapped_column(String)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime)
    accepted_by: Mapped[str | None] = mapped_column(String)
    acceptance_reason: Mapped[str | None] = mapped_column(Text)


class CampaignUpgradeBackfill(Base):
    """#1243: a team that had a backlog milestone or a parent issue when this version was first started.

    The poll gives it one campaign (``created``), or decides it gets none (``none``, with the reason). Bound to the
    team's lifetime key: a reused preset id never inherits the backfill.
    """

    __tablename__ = "campaign_upgrade_backfill"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'created', 'none')", name="ck_campaign_upgrade_backfill_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    preset_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    team_context_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CampaignSnapshot(Base):
    """#1244: one frozen campaign snapshot version (design §9). Append-only: a freeze or the Director's recompute
    adds the next version; no path updates or deletes one."""

    __tablename__ = "campaign_snapshots"
    __table_args__ = (
        UniqueConstraint("campaign_id", "version", name="uq_campaign_snapshots_version"),
        # #1260: at most one ask version per campaign, record state and calculation.
        Index("uix_campaign_snapshots_ask", "campaign_id", "fingerprint", "calculation_version", unique=True,
              sqlite_where=text("purpose = 'ask'"), postgresql_where=text("purpose = 'ask'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    calculation_version: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(String, nullable=False)  # the recorded actor kind
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    # #1260: ``final`` rows are the freeze and the Director's recomputes (versions 1, 2, ...). An ``ask`` row pins the
    # numbers that a Mail ask was made from, with a negative version (-1, -2, ...) so the final numbering never moves.
    purpose: Mapped[str] = mapped_column(String, default="final", server_default="final", nullable=False)
    # The hash of the records that the snapshot read; NULL on a final row and on a row from before this column.
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)


class CampaignPaceRequest(Base):
    """Durable pace request and its immutable checked answer, if one was submitted."""

    __tablename__ = "campaign_pace_requests"
    __table_args__ = (
        CheckConstraint("status IN ('due', 'no_author', 'open', 'answered', 'closed')",
                        name="ck_campaign_pace_status"),
        Index("uix_campaign_pace_pending", "campaign_id", unique=True,
              sqlite_where=text("status IN ('due', 'open')"),
              postgresql_where=text("status IN ('due', 'open')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(Integer, ForeignKey("campaigns.id", ondelete="CASCADE"), index=True)
    snapshot_id: Mapped[int] = mapped_column(Integer, ForeignKey("campaign_snapshots.id", ondelete="CASCADE"))
    snapshot_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, index=True)
    mail_root_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    author_role: Mapped[str | None] = mapped_column(String)
    author_member_id: Mapped[int | None] = mapped_column(Integer)
    author_slot_id: Mapped[int | None] = mapped_column(Integer)
    author_actor_id: Mapped[int | None] = mapped_column(Integer)
    author_label: Mapped[str | None] = mapped_column(String)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime)
    findings: Mapped[list[dict] | None] = mapped_column(JSON)


class CampaignFinishRun(Base):
    """The reply batch and clock for a Director-confirmed staged snapshot."""

    __tablename__ = "campaign_finish_runs"

    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True)
    deadline_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    request_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    reply_ids: Mapped[list[int | None] | None] = mapped_column(JSON, nullable=True)


class CampaignUpgradeCoverage(Base):
    """#1243: when this version was first started; the backfill is enqueued only then."""

    __tablename__ = "campaign_upgrade_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


# R01: lifetime retirement of context keys. One active key per kind and ID;
# deleting the resource retires it, whatever route performs the deletion.
CONTEXT_KEY_LIFETIME_DDL = (
    (("factory_context_keys",),
     "CREATE UNIQUE INDEX IF NOT EXISTS uix_factory_context_keys_active"
     " ON factory_context_keys (key_kind, numeric_id) WHERE retired_at IS NULL"),
    (("factory_context_keys", "agent_team_presets"),
     "CREATE TRIGGER IF NOT EXISTS trg_factory_context_keys_retire_team"
     " AFTER DELETE ON agent_team_presets BEGIN"
     " UPDATE factory_context_keys SET retired_at = CURRENT_TIMESTAMP"
     " WHERE key_kind = 'team' AND numeric_id = OLD.id AND retired_at IS NULL; END"),
    (("factory_context_keys", "team_github_scopes"),
     "CREATE TRIGGER IF NOT EXISTS trg_factory_context_keys_retire_scope"
     " AFTER DELETE ON team_github_scopes BEGIN"
     " UPDATE factory_context_keys SET retired_at = CURRENT_TIMESTAMP"
     " WHERE key_kind = 'scope' AND numeric_id = OLD.id AND retired_at IS NULL; END"),
    (("factory_context_keys", "github_work_items"),
     "CREATE TRIGGER IF NOT EXISTS trg_factory_context_keys_retire_item"
     " AFTER DELETE ON github_work_items BEGIN"
     " UPDATE factory_context_keys SET retired_at = CURRENT_TIMESTAMP"
     " WHERE key_kind = 'item' AND numeric_id = OLD.id AND retired_at IS NULL; END"),
)


def _install_context_key_lifetime_ddl(_metadata, connection, **_kwargs) -> None:
    """Create the lifetime index and triggers for the tables that exist."""
    if connection.dialect.name != "sqlite":
        return
    tables = {row[0] for row in connection.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "factory_context_keys" not in tables:
        return
    columns = {row[1] for row in connection.exec_driver_sql(
        "PRAGMA table_info(factory_context_keys)").fetchall()}
    if "retired_at" not in columns:
        # A legacy table; the compatibility migration adds the column first.
        return
    for required, statement in CONTEXT_KEY_LIFETIME_DDL:
        if set(required) <= tables:
            connection.exec_driver_sql(statement)


event.listen(Base.metadata, "after_create", _install_context_key_lifetime_ddl)


class FactoryAuditEvent(Base):
    """Durable observation-ledger event.

    The ledger observes actual results. It never approves plans, raises
    limits, retries work, releases a workspace or replays a mutation.
    Event facts and context snapshots are immutable; live references are
    deletion-safe and may become null.
    """

    __tablename__ = "factory_audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    event_kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    # observed events carry fact_source/fact_time distinct from import time.
    record_kind: Mapped[str] = mapped_column(String, default="observed", nullable=False)
    fact_source: Mapped[str | None] = mapped_column(String, nullable=True)
    fact_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Actor derivation: role from actual authentication or scheduler context.
    actor_kind: Mapped[str] = mapped_column(String, nullable=False)
    actor_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_reference: Mapped[str | None] = mapped_column(String, nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("factory_users.id", ondelete="SET NULL"), nullable=True)
    actor_credential: Mapped[str | None] = mapped_column(String, nullable=True)
    # #945: how an operator-key write reached the server (ui, mail_tool or api); empty for older events.
    via: Mapped[str | None] = mapped_column(String, nullable=True)

    # Deletion-safe live references. ON DELETE SET NULL keeps the event and
    # its snapshots after guard-permitted deletion; events never cascade
    # away and never add a deletion block.
    team_preset_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_presets.id", ondelete="SET NULL"), nullable=True)
    team_slot_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_team_slots.id", ondelete="SET NULL"), nullable=True)
    scope_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="SET NULL"), nullable=True)
    item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("github_work_items.id", ondelete="SET NULL"), nullable=True)
    revision_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("github_attempt_scope_revisions.id", ondelete="SET NULL"), nullable=True)
    request_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("github_approval_requests.id", ondelete="SET NULL"), nullable=True)

    # Immutable context keys and snapshot labels.
    team_context_key: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    scope_context_key: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    item_context_key: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Absent JSON values are SQL NULL, never JSON null (C03 rule for all
    # ledger JSON columns).
    context_snapshot: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True)

    correlation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    operation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # C07: race-safe replay identity bound to the action and the exact
    # resource. A supplied operation id never collides across resources.
    replay_key: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    sanitized_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    before_values: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    after_values: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)

    # Outcomes stay separate: action outcome records what the action
    # established; delivery outcome requires its own evidence.
    action_outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    delivery_outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    completion_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    human_review_evidence: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class FactoryResultCursor(Base):
    """A34: the fair round-robin position of later-result reconciliation.

    One row per scope. It holds only the last read ledger event ID; it is
    not a fact and never changes an attempt's identity or result.
    """

    __tablename__ = "factory_result_cursors"

    scope_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), primary_key=True)
    last_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class OperationsFinding(Base):
    """A stuck state or silent background failure the factory found in itself (#941).

    One open row per (kind, subject); a resolved row stays as history, and the same condition appearing
    again opens a new row, so the operator is told once per episode. The detail is public-safe: it names
    identifiers and counts, never prompts, tokens or raw errors.
    """

    __tablename__ = "operations_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    scope_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("team_github_scopes.id", ondelete="CASCADE"), nullable=True, index=True)
    work_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("github_work_items.id", ondelete="SET NULL"), nullable=True)
    detail: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="open", nullable=False, index=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index(
            "uix_operations_findings_open",
            "kind",
            "subject",
            unique=True,
            sqlite_where=text("status = 'open'"),
            postgresql_where=text("status = 'open'"),
        ),
    )
