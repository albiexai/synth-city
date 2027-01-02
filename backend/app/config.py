"""Application configuration using pydantic-settings."""
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.agent_config_settings import AgentConfigSettings, load_agent_config_settings


DEFAULT_GITHUB_API_BASE_URL = "https://api.github.com"
# What an unset limit means for a session that is not remembered. See user_sessions.browser_session_limits.
BUILT_IN_SESSION_LIMITS = {"user_session_max_hours": 168, "user_session_idle_minutes": 720}
# Settings of an older version that nothing reads now. They stay fields, because an unknown line in .env stops the
# controller. Each is a string or None, so that any value is accepted. Do not delete one before v4.8.
RETIRED_SETTINGS = ("signin_required", "mail_capability_tokens_required")
# These come from backend/.env only. An exported one turns Slack off. See load_settings.
SLACK_SETTINGS = ("slack_app_token", "slack_bot_token")
# The modes an admin can allow.
ALLOWABLE_PERMISSION_MODES = ("unattended", "ask", "full_access")


def listed_permission_modes(value: str) -> list[str]:
    """The entries of `supervisor_permission_modes` in order. The first one is the default."""
    return list(dict.fromkeys(entry.strip() for entry in value.split(",")))


class HostPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, allow_inf_nan=False)

    free_warning_gib: float = Field(20, gt=0)
    free_critical_gib: float = Field(5, gt=0)
    free_warning_percent: float = Field(10, gt=0, le=100)
    free_critical_percent: float = Field(3, gt=0, le=100)
    growth_gib_per_day: float = Field(50, gt=0)
    growth_warning_hours: float = Field(12, gt=0)
    growth_critical_hours: float = Field(1, gt=0)
    memory_min_mb: int | None = Field(None, gt=0)  # None inherits the legacy setting
    swap_warning_percent: float = Field(80, gt=0, le=100)
    response_warning_seconds: float = Field(1, gt=0)
    response_critical_seconds: float = Field(5, gt=0)
    mail_warning_percent: float = Field(1, gt=0, le=100)
    mail_critical_percent: float = Field(5, gt=0, le=100)
    hold_free_space: bool = True
    hold_free_files: bool = True
    hold_read_only: bool = True
    hold_growth: bool = True
    hold_windows: bool = True
    hold_memory: bool = True
    hold_swap: bool = False
    hold_response: bool = False
    hold_mail_timeouts: bool = False
    added_folders: list[str] = Field(default_factory=list, max_length=10)
    # WSL (#3447): the letter of the drive that holds the Linux disk. Empty: the factory asks Windows.
    windows_drive: str | None = Field(None, pattern="^[A-Z]?$")

    @model_validator(mode="after")
    def valid_limits_and_folders(self):
        if not (self.free_critical_gib < self.free_warning_gib
                and self.free_critical_percent < self.free_warning_percent
                and self.growth_critical_hours < self.growth_warning_hours
                and self.response_warning_seconds < self.response_critical_seconds
                and self.mail_warning_percent < self.mail_critical_percent):
            raise ValueError("warning and critical limits are out of order")
        paths = [Path(path) for path in self.added_folders]
        if len(set(paths)) != len(paths) or any(not path.is_absolute() or ".." in path.parts
                                               or "\0" in str(path) or len(str(path)) > 4096 for path in paths):
            raise ValueError("cannot be read")
        return self


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # Application settings
    app_name: str = "Albiex Synth City"
    app_version: str = "4.7.1"
    debug: bool = False

    # API settings
    api_v1_prefix: str = "/api/v1"

    # CORS settings
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    cors_credentials: bool = True
    cors_methods: list[str] = ["*"]
    cors_headers: list[str] = ["*"]

    # Database settings
    database_url: str = Field(default="sqlite+aiosqlite:///./synth_city.db", repr=False)

    # Installation health settings.
    installation_layout_path: str | None = None
    installation_check_interval_seconds: int = Field(default=600, ge=1)
    setup_checkout_root: str = "~/synth-city-repositories"

    # Process-local admission for the shared factory read projections.
    factory_read_concurrency: int = Field(default=3, ge=1, le=32)
    factory_read_requests_per_second: float = Field(default=4, ge=0.1, le=100)
    factory_read_burst: int = Field(default=24, ge=1, le=1000)
    factory_read_overload_factor: float = Field(default=0.5, ge=0.1, lt=1)

    # The OS user whose ~/.claude the Harnesses pages show as "global". Unset: the controller's own user.
    # Set it on a two-user install (controller and agents run as different users) to the agent user.
    harness_agent_user: str | None = None
    # The dedicated factory installs the restricted helper and command-scoped sudoers rule.
    team_workspace_trust_helper_enabled: bool = False

    @property
    def agent_config(self) -> AgentConfigSettings:
        return load_agent_config_settings()

    # Agent Bridge attachment settings
    bridge_attachment_dir: str = "~/.albiex-synth-city/bridge-attachments"
    bridge_attachment_agent_root: str | None = None
    bridge_attachment_max_bytes: int = 10 * 1024 * 1024
    bridge_attachment_retention_days: int = 7
    bridge_attachment_max_per_session_per_day: int = 100

    # GitHub integration (autonomous dispatch)
    github_token: str = Field(default="", repr=False)
    github_app_id: str = ""
    github_app_private_key_path: str = Field(default="", repr=False)
    github_app_bot_login: str = ""
    github_app_token_refresh_margin_seconds: int = 300
    github_dispatch_interval_seconds: int = 60
    github_check_signal_grace_seconds: int = 120
    github_owner_registration_grace_seconds: int = 120
    github_leader_ack_timeout_seconds: int = 300
    github_leader_ack_max_wait_seconds: int = Field(default=1800, ge=30, le=86400)
    github_design_ack_multiplier: int = 3
    github_owner_idle_timeout_seconds: int = 900
    github_team_idle_timeout_seconds: int = Field(default=1800, ge=30, le=86400)
    # A pending context request or handoff older than this, addressed to an idle member, is shown
    # as unanswered on the team summary and the Supervisor check-in (#752).
    mail_request_unanswered_seconds: int = Field(default=1200, ge=60, le=86400)
    # A delivered wake with no sign of activity after this delay is repeated once (#1059).
    wake_followup_enabled: bool = True
    wake_followup_delay_seconds: int = Field(default=120, ge=30, le=3600)
    github_nudge_grace_seconds: int = 180
    github_min_available_memory_mb: int = 3000
    host_monitoring: HostPolicy = Field(default_factory=HostPolicy, repr=False)
    github_stale_lease_backstop_seconds: int = 21600
    github_brief_delivery_max_nudges: int = 2
    github_continuation_proposal_expiry_seconds: int = 3600
    # #940: write the generated summary comment on ready and merge pull requests. Off until an operator enables it.
    github_publish_summaries_enabled: bool = False
    github_continuation_leader_nudge_cooldown_seconds: int = 180
    github_continuation_owner_ack_nudge_cooldown_seconds: int = 180
    github_recovery_nudge_cooldown_seconds: int = 180
    github_recovery_only_attempt: str = Field(default="", repr=False)
    # Existing external supervisors can supply their HOLD markers. Paths are never
    # exposed to agents or public coordination responses. Unreadable paths halt work.
    github_coordination_hold_paths: list[str] = Field(default_factory=list, repr=False)

    # The emergency key
    operator_token: str = Field(default="", repr=False)

    # Retired in v4.7: every person signs in. See RETIRED_SETTINGS.
    signin_required: str | None = Field(default=None, repr=False)
    # Retired in v4.7: an agent always needs its Mail token.
    mail_capability_tokens_required: str | None = Field(default=None, repr=False)

    # How a managed Supervisor may ask for permission: a comma-separated list. The first entry is the default.
    supervisor_permission_modes: str = "unattended,ask"

    # The two tokens of the Slack app: app-level (xapp-) and bot (xoxb-). Slack is set up only with both.
    slack_app_token: str = Field(default="", repr=False)
    slack_bot_token: str = Field(default="", repr=False)
    _exported_slack_names: tuple[str, ...] = PrivateAttr(default=())

    # User session lifetimes
    github_oauth_client_id: str = ""
    github_oauth_client_secret: str = Field(default="", repr=False)
    github_oauth_base_url: str = "https://github.com"
    github_api_base_url: str = Field(default=DEFAULT_GITHUB_API_BASE_URL, repr=False)
    github_device_flow_enabled: bool = False
    synth_city_public_url: str = ""

    user_session_idle_minutes: int | None = Field(
        default=None,
        ge=15,
        description=(
            "Idle expiry in minutes since recorded activity. Activity is recorded at most once every five minutes. "
            "Actual inactivity at or below the limit minus five minutes never triggers idle expiry. "
            "Actual inactivity above the limit always triggers it. In between, expiry may be up to five minutes early."
        ),
    )
    user_session_max_hours: int | None = Field(default=None, ge=1)
    mobile_session_max_hours: int = Field(default=30 * 24, ge=1)
    mobile_session_idle_minutes: int = Field(default=7 * 24 * 60, ge=15)

    # Server settings
    host: str = "127.0.0.1"
    port: int = 8000
    memory_diagnostics_enabled: bool = False
    memory_diagnostics_interval_seconds: int = Field(default=600, ge=1)

    # Test instance (scripts/e2e-instance.sh). No dispatch scheduler, no
    # start-up relay cleanup (it signals every tmux client on the host) and no
    # GitHub network access. Never set this on a real installation.
    test_instance: bool = False
    # A test instance reports these on /health, so the E2E harness can refuse
    # a server that belongs to another run. Ignored unless test_instance is set.
    test_instance_root: str = Field(default="", repr=False)
    test_instance_token: str = Field(default="", repr=False)

    @property
    def exported_slack_names(self) -> tuple[str, ...]:
        """The Slack variables that load_settings removed from the process environment. Never their values."""
        return self._exported_slack_names

    @field_validator("supervisor_permission_modes")
    @classmethod
    def _only_known_permission_modes(cls, value: str) -> str:
        if not set(listed_permission_modes(value)) <= set(ALLOWABLE_PERMISSION_MODES):
            raise ValueError(f"must list one or more of: {', '.join(ALLOWABLE_PERMISSION_MODES)}")
        return value


def slack_set_up(config: Settings) -> bool:
    return all(getattr(config, name).strip() for name in SLACK_SETTINGS)


def load_settings(**values: Any) -> Settings:
    """Build the settings of this process. An exported Slack token turns Slack off.

    Every process that the controller starts would inherit it. So it leaves the environment here, before anything
    else can start a process, and only its name is kept for the installation check.
    """
    exported = tuple(sorted(name for name in os.environ if name.lower() in SLACK_SETTINGS))
    for name in exported:
        del os.environ[name]
    loaded = Settings(**values)
    if exported:
        loaded.slack_app_token = loaded.slack_bot_token = ""
        loaded._exported_slack_names = exported
    return loaded


# Global settings instance
settings = load_settings()
