import pytest
from pydantic import TypeAdapter, ValidationError

from app.services.factory_setup.contracts import (
    BindSupervisor,
    BranchName,
    CheckoutPlan,
    ComputerChange,
    DirectoryIdentity,
    ExistingCheckout,
    FirstSupervisor,
    LabelPlan,
    PreflightFacts,
    SetupAuditRecord,
    SetupRequest,
    SupervisorWorktree,
)
from app.services.factory_setup.plan import build_plan, plan_hash


@pytest.fixture
def request_data():
    return {"repo_owner": "Example-Org", "repo_name": "project.name", "harness": "codex-cli"}


@pytest.mark.parametrize("field,limit", [
    ("repo_owner", 39), ("repo_name", 100), ("base_ref", 255),
    ("team_name", 100), ("repo_path", 4096),
])
@pytest.mark.parametrize("invalid", ["line\nbreak", "control\x1bcode", "-leading", "too-long"])
def test_setup_request_refuses_unsafe_text(request_data, field, limit, invalid):
    prefix = "origin/" if field == "base_ref" else ""
    if invalid == "too-long":
        invalid = "a" * (limit + 1 - len(prefix))
    invalid = prefix + invalid
    with pytest.raises(ValidationError):
        SetupRequest.model_validate(request_data | {field: invalid})


@pytest.mark.parametrize("invalid", [
    {"repo_owner": "bad--owner"}, {"repo_owner": "owner_1"},
    {"repo_owner": "owner__octo"}, {"repo_owner": "owner_octo-long"},
    {"repo_owner": "owner_123456789"}, {"repo_owner": "owner-_octo"},
    {"repo_name": ".."}, {"repo_name": "repo/name"}, {"base_ref": "origin/a..b"},
    {"base_ref": "origin/a.lock/b"}, {"base_ref": "origin/-branch"},
    {"base_ref": "origin/a@{b"}, {"base_ref": "origin/a//b"},
    {"base_ref": "origin/refs/heads/main"}, {"base_ref": "origin/" + "a" * 40},
    {"base_ref": "origin/" + "F" * 40},
    {"harness": "other"}, {"builders": True}, {"builders": "2"},
    {"builders": 0}, {"builders": 5}, {"charter": "arbitrary instructions"},
])
def test_setup_request_is_strict(request_data, invalid):
    with pytest.raises(ValidationError):
        SetupRequest.model_validate(request_data | invalid)
    if "base_ref" in invalid:
        with pytest.raises(ValidationError):
            TypeAdapter(BranchName).validate_python(invalid["base_ref"].removeprefix("origin/"))


@pytest.mark.parametrize("owner", ["mona-cat_octo", "a_123", "a" * 30 + "_12345678"])
def test_setup_request_accepts_managed_owner(request_data, owner):
    request = SetupRequest.model_validate(request_data | {"repo_owner": owner})
    assert request.repo_owner == owner
    assert request.base_ref == "origin/HEAD"


@pytest.fixture
def request_model(request_data):
    return SetupRequest.model_validate(request_data)


@pytest.fixture
def facts():
    return PreflightFacts(
        owner_user_id=10,
        repo_owner="Example-Org", repo_name="Project.Name", repository_id=1234,
        checkout=CheckoutPlan(
            path="/home/example/repos/Example-Org/Project.Name/main", clone=False,
            existing=ExistingCheckout(
                fetch_origin="https://github.com/Example-Org/Project.Name.git",
                push_origin="git@github.com:Example-Org/Project.Name.git",
                folder=DirectoryIdentity(device=1, inode=2),
                git_folder=DirectoryIdentity(device=1, inode=3),
            ),
        ),
        base_branch="main", base_commit="a" * 40,
        dispatch_label=LabelPlan(name="Albiex-Synth-City-Ready", create=False),
        design_label=LabelPlan(name="albiex-synth-city-design", create=True),
        supervisor=FirstSupervisor(
            actor_id=12, expected_binding_version=1,
            expected_team_context_key="team-key", permission_mode="ask",
            model=None, effort=None, session_id=None,
            worktree=SupervisorWorktree(path="/home/example/supervisor", branch="supervisor/12", existing=False),
        ),
        reused_records=(SetupAuditRecord(
            setup_id="setup-one", step="team", plan_hash="a" * 64, owner_user_id=10,
            repository_id=1234, team_name="Project.Name", checkout_path="/home/example/repos/Example-Org/Project.Name/main",
            team_id=5, team_context_key="team-key",
        ),),
        computer_changes=(ComputerChange(kind="folder_trust", path="/home/example/supervisor"),),
    )


@pytest.mark.parametrize("builders", [1, 4])
def test_roster_and_scope_are_fixed(request_model, facts, builders):
    plan = build_plan(request_model.model_copy(update={"builders": builders}), facts)
    assert plan.team_name == "Project.Name"
    assert plan.harness == "codex-cli"
    assert [(slot.display_name, slot.role) for slot in plan.roster] == [
        ("Leader", "Leader"),
        *[(f"Builder {number}", "Worker") for number in range(1, builders + 1)],
        ("Reviewer", "verifier"),
    ]
    assert plan.scope.model_dump() == {
        "merge_policy": "human", "enabled": False, "github_auth_mode": "ambient",
        "max_approval_rounds": 3, "max_concurrent_dispatched": 1,
        "max_verification_retries": 1, "max_auto_merges_per_day": 0,
        "max_build_parallelism": 1, "builds_out_of_tree": False,
        "dispatch_label": "Albiex-Synth-City-Ready", "design_label": "albiex-synth-city-design",
    }
    assert plan.autonomy_enabled is False


def test_same_facts_give_same_full_hash(request_model, facts):
    first = build_plan(request_model, facts)
    second = build_plan(SetupRequest.model_validate(request_model.model_dump()),
                        PreflightFacts.model_validate(facts.model_dump()))
    assert first == second
    assert plan_hash(first) == plan_hash(second)
    assert len(plan_hash(first)) == 64
    with pytest.raises(ValidationError):
        first.checkout.path = "/changed"


# Change one field at a time, including fixed fields. model_copy lets this test
# exercise the hash even for invalid plans, without permitting their construction.
@pytest.mark.parametrize("field,replacement", [
    ("format_version", 2), ("owner_user_id", 11), ("repo_owner", "example"),
    ("repo_name", "Other"), ("repository_id", 1235),
    ("checkout.path", "/changed"), ("checkout.clone", True),
    ("checkout.existing.fetch_origin", "git@github.com:example/project.git"),
    ("checkout.existing.push_origin", "https://github.com/example/project.git"),
    ("checkout.existing.folder.device", 5), ("checkout.existing.folder.inode", 6),
    ("checkout.existing.git_folder.device", 5), ("checkout.existing.git_folder.inode", 6),
    ("base_branch", "release/v1"), ("base_commit", "b" * 40),
    ("dispatch_label.name", "albiex-synth-city-ready"), ("dispatch_label.create", True),
    ("design_label.name", "ALBIEX-SYNTH-CITY-DESIGN"), ("design_label.create", False),
    # Changing the discriminator alone makes an intentionally invalid model.
    pytest.param("supervisor.purpose", "bind_supervisor",
                 marks=pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")),
    ("supervisor.actor_id", 13),
    ("supervisor.expected_binding_version", 2), ("supervisor.expected_team_context_key", "new-key"),
    ("supervisor.permission_mode", "unattended"), ("supervisor.model", "different"),
    ("supervisor.effort", "high"), ("supervisor.session_id", 42),
    ("supervisor.worktree.path", "/elsewhere"), ("supervisor.worktree.branch", "supervisor/13"),
    ("supervisor.worktree.existing", True), ("supervisor.worktree.branch_exists", True),
    ("supervisor.worktree.branch_commit", "c" * 40), ("supervisor.worktree.head_ref", "other"),
    ("supervisor.worktree.head_commit", "d" * 40),
    ("supervisor.worktree.identity", ExistingCheckout(
        fetch_origin="https://github.com/example/project.git",
        push_origin="git@github.com:example/project.git",
        folder=DirectoryIdentity(device=1, inode=7), git_folder=DirectoryIdentity(device=1, inode=8))),
    ("reused_records", ()), ("reused_records.0.setup_id", "setup-two"),
    ("reused_records.0.step", "scope"), ("reused_records.0.plan_hash", "b" * 64),
    ("reused_records.0.owner_user_id", 11), ("reused_records.0.repository_id", 1235),
    ("reused_records.0.team_name", "Other"), ("reused_records.0.checkout_path", "/other"),
    ("reused_records.0.team_id", 6), ("reused_records.0.team_context_key", "another"),
    ("reused_records.0.leader_slot_id", 9), ("reused_records.0.scope_id", 10),
    ("reused_records.0.scope_context_key", "scope-key"), ("reused_records.0.actor_id", 11),
    ("computer_changes", ()), ("computer_changes.0.kind", "worktree"),
    ("computer_changes.0.path", "/other"),
    ("team_name", "Different"), ("harness", "claude-code"), ("roster", ()),
    ("roster.0.display_name", "Other"), ("roster.0.role", "Worker"),
    ("autonomy_enabled", True), ("scope.merge_policy", "auto"),
    ("scope.enabled", True), ("scope.github_auth_mode", "app"),
    ("scope.max_approval_rounds", 4), ("scope.max_concurrent_dispatched", 2),
    ("scope.max_verification_retries", 2), ("scope.max_auto_merges_per_day", 1),
    ("scope.max_build_parallelism", 2), ("scope.builds_out_of_tree", True),
    ("scope.dispatch_label", "Other-Ready"), ("scope.design_label", "Other-Design"),
    ("bind.actor_id", 8), ("bind.session_id", 43), ("bind.source_team_id", 4),
    ("bind.expected_binding_version", 3), ("bind.expected_team_context_key", "another-source"),
])
def test_each_plan_field_changes_hash(request_model, facts, field, replacement):
    if field.startswith("bind."):
        supervisor = BindSupervisor(actor_id=7, session_id=42, source_team_id=3,
                                    expected_binding_version=2, expected_team_context_key="source-key")
        facts = facts.model_copy(update={"supervisor": supervisor})
        field = field.replace("bind.", "supervisor.", 1)
    plan = build_plan(request_model, facts)

    def change(value, path):
        name, _, rest = path.partition(".")
        if isinstance(value, tuple):
            index = int(name)
            result = change(value[index], rest) if rest else replacement
            return value[:index] + (result,) + value[index + 1:]
        return value.model_copy(update={name: change(getattr(value, name), rest) if rest else replacement})

    assert plan_hash(change(plan, field)) != plan_hash(plan)


def test_bind_plan_records_the_proposing_session(request_model, facts):
    supervisor = BindSupervisor(actor_id=7, session_id=42, source_team_id=3,
                                expected_binding_version=2, expected_team_context_key="source-key")
    plan = build_plan(request_model, facts.model_copy(update={"supervisor": supervisor}))
    assert plan.supervisor == supervisor
    assert plan_hash(plan) != plan_hash(build_plan(request_model, facts))


@pytest.mark.parametrize("changes", [
    {"team_context_key": None}, {"team_id": None}, {"step": "leader"},
    {"step": "scope", "leader_slot_id": 9}, {"plan_hash": "a" * 12},
    {"step": "supervisor", "leader_slot_id": 9, "scope_id": 10, "scope_context_key": "scope-key"},
])
def test_audit_record_requires_lifetime_keys_and_full_hash(facts, changes):
    with pytest.raises(ValidationError):
        SetupAuditRecord.model_validate(facts.reused_records[0].model_dump() | changes)


def test_existing_checkout_requires_safe_origins_and_identity(facts):
    with pytest.raises(ValidationError):
        CheckoutPlan(path=facts.checkout.path, clone=False)
    with pytest.raises(ValidationError):
        CheckoutPlan(path=facts.checkout.path, clone=True, existing=facts.checkout.existing)
    with pytest.raises(ValidationError):
        ExistingCheckout.model_validate(facts.checkout.existing.model_dump() | {
            "fetch_origin": "https://fake-value@github.com/example/project.git",
        })


@pytest.mark.parametrize("changes", [
    {"branch_exists": True}, {"existing": True}, {"head_commit": "a" * 40},
])
def test_existing_supervisor_worktree_requires_resolved_facts(facts, changes):
    with pytest.raises(ValidationError):
        SupervisorWorktree.model_validate(facts.supervisor.worktree.model_dump() | changes)
