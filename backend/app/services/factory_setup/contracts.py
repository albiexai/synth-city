"""Pure request, preflight and provenance contracts for factory setup."""

import re
from typing import Annotated, Literal, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


class SetupModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, validate_default=True)


Harness = Literal["claude-code", "codex-cli"]
PermissionMode = Literal["unattended", "ask", "full_access"]
SetupPurpose = Literal["first_supervisor", "bind_supervisor"]
SetupStep = Literal["accepted", "prepare", "team", "leader", "scope", "supervisor"]
PositiveId = Annotated[int, Field(gt=0)]
BindingVersion = Annotated[int, Field(ge=0)]
SetupId = Annotated[str, Field(min_length=1, max_length=128)]
PlanHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
LifetimeKey = Annotated[str, Field(min_length=1)]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


def _safe_text(value: str) -> str:
    if not value.isprintable() or value != value.strip() or value.startswith("-"):
        raise ValueError("Text must be printable, on one line and must not start with a dash")
    return value


def _github_owner(value: str) -> str:
    # GitHub.com managed users have an underscore and a 3-8 character enterprise shortcode.
    if not re.fullmatch(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*(?:_[a-zA-Z0-9]{3,8})?", value):
        raise ValueError("Invalid GitHub owner name")
    return value


def _github_repo(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", value) or value in {".", ".."}:
        raise ValueError("Invalid GitHub repository name")
    return value


def _git_branch(value: str) -> str:
    # Validate Git and GitHub branch rules without starting a process.
    if (value == "HEAD" or value.startswith(("-", "refs/")) or value.endswith(".")
            or re.fullmatch(r"[0-9a-fA-F]{40}", value)
            or ".." in value or "@{" in value or any(char in value for char in " ~^:?*[\\")
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
        raise ValueError("Invalid Git branch name")
    return value


def _base_ref(value: str) -> str:
    if not value.startswith("origin/"):
        raise ValueError("Base ref must name an origin branch")
    if value != "origin/HEAD":
        _git_branch(value.removeprefix("origin/"))
    return value


OwnerName = Annotated[str, Field(min_length=1, max_length=39), AfterValidator(_safe_text), AfterValidator(_github_owner)]
RepoName = Annotated[str, Field(min_length=1, max_length=100), AfterValidator(_safe_text), AfterValidator(_github_repo)]
BaseRef = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_safe_text), AfterValidator(_base_ref)]
BranchName = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_safe_text), AfterValidator(_git_branch)]
TeamName = Annotated[str, Field(min_length=1, max_length=100), AfterValidator(_safe_text)]
CheckoutPath = Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_safe_text)]
BuilderCount = Annotated[int, Field(ge=1, le=4)]


class SetupRequest(SetupModel):
    repo_owner: OwnerName
    repo_name: RepoName
    base_ref: BaseRef = "origin/HEAD"
    repo_path: CheckoutPath | None = None
    team_name: TeamName | None = None
    harness: Harness
    builders: BuilderCount = 2


class RosterSlot(SetupModel):
    display_name: str
    role: Literal["Leader", "Worker", "verifier"]


class DirectoryIdentity(SetupModel):
    device: Annotated[int, Field(ge=0)]
    inode: Annotated[int, Field(ge=0)]


Origin = Annotated[str, Field(
    pattern=r"(?i)^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)[a-z0-9_.-]+/[a-z0-9_.-]+$",
)]


class ExistingCheckout(SetupModel):
    # Preflight supplies effective origins only after it has excluded credentials.
    fetch_origin: Origin
    push_origin: Origin
    folder: DirectoryIdentity
    git_folder: DirectoryIdentity


class CheckoutPlan(SetupModel):
    path: CheckoutPath
    clone: bool
    existing: ExistingCheckout | None = None

    @model_validator(mode="after")
    def checkout_identity(self):
        if self.clone == (self.existing is not None):
            raise ValueError("Existing checkout needs both origins and folder identities")
        return self


class LabelPlan(SetupModel):
    name: str
    create: bool


class SupervisorWorktree(SetupModel):
    # For a new actor, the path and branch contain the literal {actor_id}.
    # The factory allocates this id when it reserves the launch.
    path: CheckoutPath
    branch: str
    existing: bool
    branch_exists: bool = False
    branch_commit: Commit | None = None
    head_ref: str | None = None
    head_commit: Commit | None = None
    identity: ExistingCheckout | None = None

    @model_validator(mode="after")
    def worktree_identity(self):
        if self.branch_exists != (self.branch_commit is not None):
            raise ValueError("Existing Supervisor branch needs its commit")
        if self.existing:
            if self.identity is None or self.head_commit is None:
                raise ValueError("Existing Supervisor worktree needs its identity and head commit")
        elif self.identity is not None or self.head_ref is not None or self.head_commit is not None:
            raise ValueError("Absent Supervisor worktree has no identity or head")
        return self


class FirstSupervisor(SetupModel):
    purpose: Literal["first_supervisor"] = "first_supervisor"
    actor_id: PositiveId | None  # None means a new actor, never an arbitrary existing one.
    expected_binding_version: BindingVersion
    expected_team_context_key: LifetimeKey | None
    permission_mode: PermissionMode
    model: str | None
    effort: str | None
    session_id: PositiveId | None
    worktree: SupervisorWorktree


class BindSupervisor(SetupModel):
    purpose: Literal["bind_supervisor"] = "bind_supervisor"
    actor_id: PositiveId
    session_id: PositiveId
    source_team_id: PositiveId
    expected_binding_version: BindingVersion
    expected_team_context_key: LifetimeKey


SupervisorPlan = Annotated[FirstSupervisor | BindSupervisor, Field(discriminator="purpose")]


class ComputerChange(SetupModel):
    kind: Literal["worktree", "folder_trust", "mail_configuration"]
    path: CheckoutPath


class SetupAuditRecord(SetupModel):
    """Fixed projection of a durable setup event, with the full accepted hash."""

    setup_id: SetupId
    step: SetupStep
    plan_hash: PlanHash
    owner_user_id: PositiveId
    repository_id: PositiveId
    team_name: TeamName
    checkout_path: CheckoutPath
    team_id: PositiveId | None = None
    team_context_key: LifetimeKey | None = None
    leader_slot_id: PositiveId | None = None
    scope_id: PositiveId | None = None
    scope_context_key: LifetimeKey | None = None
    actor_id: PositiveId | None = None

    @model_validator(mode="after")
    def lifetime_keys(self):
        if (self.team_id is None) != (self.team_context_key is None):
            raise ValueError("Team id and lifetime key must be supplied together")
        if (self.scope_id is None) != (self.scope_context_key is None):
            raise ValueError("Scope id and lifetime key must be supplied together")
        if self.step in {"team", "leader", "scope", "supervisor"} and self.team_id is None:
            raise ValueError("Setup step needs the team lifetime key")
        if self.step in {"leader", "scope", "supervisor"} and self.leader_slot_id is None:
            raise ValueError("Setup step needs the Leader id")
        if self.step in {"scope", "supervisor"} and self.scope_id is None:
            raise ValueError("Setup step needs the scope lifetime key")
        if self.step == "supervisor" and self.actor_id is None:
            raise ValueError("Supervisor step needs the actor id")
        return self


class ProvenanceLookup(Protocol):
    async def __call__(
        self, *, owner_user_id: int, repository_id: int, team_name: str, checkout_path: str,
    ) -> tuple[SetupAuditRecord, ...]:
        """Return durable setup events for the resolved target, ordered by event id.

        S4 verifies current lifetime keys and ownership. A name match alone is
        not provenance. S2 uses these records to select the records it can reuse.
        """
        ...


class PreflightFacts(SetupModel):
    """Fully resolved facts supplied only by the privileged preflight in S2."""

    owner_user_id: PositiveId
    repo_owner: OwnerName
    repo_name: RepoName
    repository_id: PositiveId
    checkout: CheckoutPlan
    base_branch: BranchName
    base_commit: Commit
    dispatch_label: LabelPlan
    design_label: LabelPlan
    supervisor: SupervisorPlan
    reused_records: tuple[SetupAuditRecord, ...]
    computer_changes: tuple[ComputerChange, ...]
