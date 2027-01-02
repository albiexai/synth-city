"""Terminal setup uses a single approved plan and a separate launch confirmation."""

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest
from app.cli import setup
from app.cli.local_session import LocalSessionError
from app.services.factory_setup.contracts import (
    BindSupervisor, CheckoutPlan, ComputerChange, FirstSupervisor, SetupRequest, SupervisorWorktree,
)
from app.services.factory_setup.plan import build_plan, plan_hash

from tests.test_factory_setup_plan import facts  # noqa: F401

ARGS = ["--repo", "Example-Org/project.name", "--harness", "codex-cli"]
SETUPS = "/factory/setups"
LAUNCH = "/agent-teams/presets/5/launch"
LAUNCH_HASH = "b" * 64
SETUP_ID = str(UUID(int=7))


@pytest.fixture
def terminal(monkeypatch, facts, capsys):  # noqa: F811 - imported pytest fixture
    request = SetupRequest(repo_owner="Example-Org", repo_name="project.name", harness="codex-cli")
    plan = build_plan(request, facts)
    digest = plan_hash(plan)
    slots = [{"slot_id": i, "slot_name": slot.display_name, "provider": plan.harness,
              "repo_id": "fixture", "repo_path": plan.checkout.path, "repo_name": plan.repo_name,
              "action": "reuse" if i == 1 else "spawn", "status": "ready",
              "reasons": ["A bound session is available"] if i == 1 else ["Start a new session"],
              "warnings": [f"Warning for {slot.display_name}"]}
             for i, slot in enumerate(plan.roster, 1)]
    launch_plan = {"preset_id": 5, "preset_name": plan.team_name, "plan_hash": LAUNCH_HASH,
                   "generated_at": "2027-01-01T10:00:00Z", "can_launch": True, "items": slots,
                   "reuse_count": 1, "spawn_count": len(slots) - 1}
    launch_result = {"launch_id": 19, "preset_id": 5, "preset_name": plan.team_name, "plan_hash": LAUNCH_HASH,
                     "status": "completed", "launched_at": "2027-01-01T10:00:00Z",
                     "completed_at": "2027-01-01T10:00:01Z",
                     "items": [dict(slot, status="reused" if slot["action"] == "reuse" else "spawned")
                               for slot in slots]}
    state = {"setup_id": SETUP_ID, "plan_hash": digest, "status": "completed",
             "completed_steps": ["accepted", "prepare", "team", "leader", "scope", "supervisor"],
             "last_step": "supervisor", "error_code": None, "team_id": 5, "leader_slot_id": 1,
             "scope_id": 6, "actor_id": 12}
    case = SimpleNamespace(calls=[], prompts=[], entered=0, exited=0, request=request.model_dump(mode="json"),
                           hash=digest, preview={"status": "repairable", "checks": {
                               "label": {"status": "repairable", "code": "label_missing", "remedy": "Create label."},
                           }, "deferred": [], "plan": plan.model_dump(mode="json"), "plan_hash": digest},
                           state=state, states=[], launch_plan=launch_plan, launch_result=launch_result)

    def send(method, path, *, json=None, timeout=10):
        case.calls.append((method, path, json, timeout))
        assert case.entered == 1 and case.exited == 0
        if path == f"{SETUPS}/preview":
            return case.preview
        if path == SETUPS:
            return {"setup_id": SETUP_ID, "status": "running"}
        if path == f"{SETUPS}/{SETUP_ID}":
            return case.states.pop(0) if case.states else case.state
        if path == "/agent-teams/presets/5/plan-launch":
            return case.launch_plan
        if path == LAUNCH:
            if isinstance(case.launch_result, Exception):
                raise case.launch_result
            return case.launch_result
        pytest.fail(f"Unexpected request to {path}")

    @contextmanager
    def session():
        case.entered += 1
        try:
            yield SimpleNamespace(request=send)
        finally:
            case.exited += 1

    def answers(*values):
        replies = iter(values)

        def ask(prompt):
            case.prompts.append(prompt)
            return next(replies)

        monkeypatch.setattr("builtins.input", ask)

    case.answers = answers
    monkeypatch.setattr(setup, "local_session", session)
    class TerminalStreams:
        stdin = SimpleNamespace(isatty=lambda: True)
        stdout = SimpleNamespace(isatty=lambda: True)

        @property
        def stderr(self):
            return sys.stderr

    monkeypatch.setattr(setup, "sys", TerminalStreams())
    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    return case


def paths(case):
    return [path for _, path, _, _ in case.calls]


@pytest.mark.parametrize("answer", ["yes", "YES", "y", " yes", "yes ", "", "no"])
def test_only_yes_starts_the_approved_setup(terminal, answer, capsys):
    terminal.answers(answer, "no")
    assert setup.main(ARGS) == 0
    assert (SETUPS in paths(terminal)) == (answer == "yes")
    if answer == "yes":
        assert terminal.calls[1][2] == {"request": terminal.request, "plan_hash": terminal.hash}
        assert paths(terminal) == [f"{SETUPS}/preview", SETUPS, f"{SETUPS}/{SETUP_ID}", "/agent-teams/presets/5/plan-launch"]
    else:
        assert paths(terminal) == [f"{SETUPS}/preview"]
    assert terminal.entered == terminal.exited == 1
    assert terminal.hash in capsys.readouterr().out


@pytest.mark.parametrize("path", [None, "project"])
def test_dry_run_stops_after_preview(terminal, capsys, monkeypatch, path):
    terminal.answers()
    monkeypatch.setenv("SYNTH_CITY_SETUP_WORKDIR", "/home/example")
    assert setup.main([*ARGS, "--dry-run", *(["--path", path] if path else [])]) == 0
    assert paths(terminal) == [f"{SETUPS}/preview"]
    assert terminal.calls[0][2]["repo_path"] == ("/home/example/project" if path else None)
    assert not terminal.prompts
    assert terminal.entered == terminal.exited == 1
    output = capsys.readouterr().out
    assert output.index(f"Plan hash: {terminal.hash}") < output.index("Setup summary:") < output.index("Dry run.")


@pytest.mark.parametrize("status", ["blocked", "unknown"])
def test_blocked_check_shows_its_remedy(terminal, status, capsys):
    terminal.preview = {"status": status, "checks": {"harness": {
        "status": status, "code": "harness_missing", "remedy": "Run codex --version and preview again.",
    }}, "deferred": [], "plan": None, "plan_hash": None}
    terminal.answers()
    assert setup.main(ARGS) == 2
    assert "Run codex --version" in capsys.readouterr().out
    assert paths(terminal) == [f"{SETUPS}/preview"]


@pytest.mark.parametrize("disposition", ["changed", "blocked", "adopt"])
def test_changed_launch_plan_does_not_repeat_or_adopt(terminal, capsys, disposition):
    if disposition == "blocked":
        terminal.launch_plan["can_launch"] = False
    elif disposition == "adopt":
        terminal.launch_plan["items"][0]["action"] = "adopt"
    terminal.launch_result = LocalSessionError("The launch plan changed.", status=409, code="plan_conflict",
                                               proven_non_write=True)
    terminal.answers("yes", "yes")
    assert setup.main(ARGS) == 2
    if disposition != "changed":
        assert LAUNCH not in paths(terminal) and len(terminal.prompts) == 1
        assert "blocked" in capsys.readouterr().out
        return
    assert paths(terminal).count(LAUNCH) == 1
    options = terminal.calls[-2][2]
    assert terminal.calls[-1][2] == options | {"confirm_plan_hash": LAUNCH_HASH}
    assert options["reuse_existing"] is True
    assert options["adopt_unbound_sessions"] is False
    assert options["skip_plan_confirmation"] is False
    out = capsys.readouterr()
    assert "plan changed" in (out.out + out.err).lower()


@pytest.mark.parametrize("unclear", [None, LocalSessionError("The controller gave no usable answer."),
                                    LocalSessionError("The plan changed during launch.", status=409, code="plan_conflict")])
def test_unclear_launch_result_is_not_repeated(terminal, unclear, capsys):
    terminal.launch_result = unclear
    terminal.answers("yes", "yes")
    assert setup.main(ARGS) == 2
    assert paths(terminal).count(LAUNCH) == 1
    assert terminal.entered == terminal.exited == 1
    out = capsys.readouterr()
    assert "unclear" in (out.out + out.err).lower()


@pytest.mark.parametrize("which", ["stdin", "stdout"])
def test_no_terminal_exits_three_without_sign_in(terminal, monkeypatch, which, capsys):
    monkeypatch.setattr(getattr(setup.sys, which), "isatty", lambda: False)
    assert setup.main(ARGS) == 3
    assert terminal.entered == 0 and not terminal.calls
    assert "terminal" in capsys.readouterr().err.lower()


def test_success_displays_every_launch_action_and_warning(terminal, capsys):
    terminal.states = [dict(terminal.state, status="running", completed_steps=["accepted"], last_step="accepted"),
                       dict(terminal.state, status="running", completed_steps=["accepted", "prepare"], last_step="prepare")]
    terminal.answers("yes", "yes")
    assert setup.main(ARGS) == 0
    output = capsys.readouterr().out
    for item in terminal.launch_plan["items"]:
        assert item["slot_name"] in output and item["action"] in output and item["warnings"][0] in output
    assert terminal.prompts[-1] == "Start these agents now? Type yes to continue: "
    assert LAUNCH_HASH in output
    assert paths(terminal).count(f"{SETUPS}/{SETUP_ID}") == 3
    assert "Approval recorded" in output and "Repository prepared" in output
    assert "Supervisor" in output and "automatic work" in output
    assert terminal.entered == terminal.exited == 1


@pytest.mark.parametrize("status,code,remedy", [
    ("failed", "setup_supervisor_failed", "Review its state"),
    ("interrupted", None, "Review its state"),
    ("failed", "setup_supervisor_trust_failed", "trust could not be prepared"),
    ("failed", "setup_supervisor_trust_pending", "answer the trust question"),
])
def test_incomplete_setup_does_not_offer_launch(terminal, capsys, status, code, remedy):
    terminal.state.update(status=status, completed_steps=["accepted", "prepare"], last_step="prepare",
                          error_code=code, team_id=None, leader_slot_id=None, scope_id=None, actor_id=None)
    terminal.answers("yes")
    assert setup.main(ARGS) == 2
    assert remedy in capsys.readouterr().out
    assert paths(terminal) == [f"{SETUPS}/preview", SETUPS, f"{SETUPS}/{SETUP_ID}"]
    assert terminal.entered == terminal.exited == 1


def test_preview_hash_mismatch_refuses_before_approval(terminal):
    terminal.preview["plan_hash"] = "c" * 64
    terminal.answers()
    assert setup.main(ARGS) == 2
    assert paths(terminal) == [f"{SETUPS}/preview"]
    assert not terminal.prompts


@pytest.mark.parametrize("kind", ["existing", "new", "bind"])
def test_summary_shows_the_validated_plan_before_approval(terminal, facts, monkeypatch, capsys, kind):  # noqa: F811
    if kind == "new":
        facts = facts.model_copy(update={
            "checkout": CheckoutPlan(path=facts.checkout.path, clone=True),
            "reused_records": (),
            "supervisor": FirstSupervisor(actor_id=None, expected_binding_version=0,
                expected_team_context_key=None, permission_mode="ask", model=None, effort=None, session_id=None,
                worktree=SupervisorWorktree(path="/home/example/supervisors/{actor_id}",
                    branch="supervisor/{actor_id}", existing=False)),
        })
    elif kind == "bind":
        facts = facts.model_copy(update={"supervisor": BindSupervisor(actor_id=12, session_id=9,
            source_team_id=7, expected_binding_version=1, expected_team_context_key="source-team-key")})
    changes = tuple(ComputerChange(kind=name, path=f"/home/example/{name}")
                    for name in ("worktree", "folder_trust", "mail_configuration"))
    plan = build_plan(SetupRequest.model_validate(terminal.request), facts.model_copy(update={"computer_changes": changes}))
    if kind == "existing":
        leader = plan.roster[0].model_copy(update={"display_name": "Leader\x1b[2J"})
        plan = plan.model_copy(update={"roster": (leader, *plan.roster[1:])})
    digest = plan_hash(plan)
    terminal.preview.update(plan=plan.model_dump(mode="json"), plan_hash=digest)
    check_names = {"harness.binary": "Harness installation", "harness.login": "Harness sign-in",
                   "harness.agent_mail": "Harness Agent Mail", "harness.codex_login_expiry": "Codex access token expiry"}
    terminal.preview["checks"].update({key: {"status": "ready", "code": "fixture_ready", "remedy": "No action required."}
                                       for key in check_names})

    captured = []

    def cancel(prompt):
        captured.append((prompt, capsys.readouterr().out))
        return "no"

    monkeypatch.setattr("builtins.input", cancel)
    assert setup.main(ARGS) == 0
    assert paths(terminal) == [f"{SETUPS}/preview"]
    (prompt, output), = captured
    assert prompt == "Apply this setup plan? Type yes to continue: "
    assert "\x1b" not in output
    full, summary = output.split("Setup summary:\n", 1)
    raw = full.split("Full setup plan:\n", 1)[1].split("\nPlan hash:", 1)[0]
    assert json.loads(raw) == plan.model_dump(mode="json")
    assert full.rstrip().endswith(f"Plan hash: {digest}")
    for name in check_names.values():
        assert f"{name}: ready. No action required." in full
    assert f"Repository: {plan.repo_owner}/{plan.repo_name}" in summary
    assert f"Branch: {plan.base_branch}" in summary and plan.base_commit in summary
    checkout_action = "New clone" if plan.checkout.clone else "Use existing checkout"
    assert f"{checkout_action}: {plan.checkout.path}" in summary
    assert f"Create label: {plan.design_label.name}" in summary
    assert f"Keep label: {plan.dispatch_label.name}" in summary
    assert plan.team_name in summary and plan.harness in summary
    for member in plan.roster:
        name = member.display_name.replace("\x1b", "\\u001b")
        assert f"{name} ({member.role})" in summary
    if kind == "bind":
        assert "Bind existing Supervisor 12 from team 7 (session 9)" in summary
    else:
        assert ("New Supervisor" if kind == "new" else "Existing Supervisor 12") in summary
        assert f"Permission mode: {plan.supervisor.permission_mode}" in summary
        assert plan.supervisor.worktree.path in summary and plan.supervisor.worktree.branch in summary
    for change in changes:
        assert f"{change.kind.replace('_', ' ').capitalize()}: {change.path}" in summary
    for record in plan.reused_records:
        assert f"Reuse recorded step: {record.step}" in summary
    assert "Automatic work: team off, repository scope off." in summary
    assert summary.rstrip().endswith("Merge policy: a person merges.")
