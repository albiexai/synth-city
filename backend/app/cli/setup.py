"""Set up a repository from a proved local session, with two explicit approvals."""

import json
import os
import re
import sys
import time
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from app.cli.doctor import _Parser
from app.cli.local_session import (
    SAFE_ERROR_MESSAGES,
    LocalSession,
    LocalSessionError,
    local_session,
)
from app.models.schemas import AgentTeamLaunchPlan, AgentTeamLaunchResult
from app.services.factory_setup.contracts import FirstSupervisor, SetupRequest
from app.services.factory_setup.plan import SetupPlan, plan_hash

_SETUPS = "/factory/setups"
_LONG_REQUEST_LIMIT = 180
_STATE_REQUEST_LIMIT = 30
_STEPS = ("accepted", "prepare", "team", "leader", "scope", "supervisor")
_STEP_TEXT = ("Approval recorded", "Repository prepared", "Team created", "Leader set",
              "Repository scope saved", "Supervisor ready")
_CHECK_STATES = ("ready", "repairable", "blocked", "unknown")
_HARNESS_CHECK_NAMES = {
    "harness.binary": "Harness installation",
    "harness.login": "Harness sign-in",
    "harness.agent_mail": "Harness Agent Mail",
    "harness.codex_login_expiry": "Codex access token expiry",
}
_LAUNCH_OPTIONS = {"reuse_existing": True, "adopt_unbound_sessions": False,
                   "include_disabled": False, "skip_plan_confirmation": False}


def _visible(text: str) -> str:
    """Keep terminal control characters out of controller-supplied descriptions."""
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in text)


def _request(args) -> SetupRequest:
    repository = args.repo if args.repo is not None else input("GitHub repository (OWNER/NAME): ")
    owner, separator, name = repository.partition("/")
    if not separator:
        raise ValueError("A GitHub repository needs an owner and name.")
    harness = args.harness if args.harness is not None else input("Harness (claude-code or codex-cli): ")
    request = SetupRequest.model_validate({"repo_owner": owner, "repo_name": name, "harness": harness,
                                          "builders": args.builders, "repo_path": args.path, "team_name": args.team})
    if request.repo_path is not None:
        path = Path(request.repo_path).expanduser()
        if not path.is_absolute():
            path = Path(os.environ.get("SYNTH_CITY_SETUP_WORKDIR") or Path.cwd()) / path
        request = SetupRequest.model_validate(request.model_dump() | {"repo_path": str(path)})
    return request


def _show_setup_summary(plan: SetupPlan) -> None:
    checkout_action = "New clone" if plan.checkout.clone else "Use existing checkout"
    lines = [
        "Setup summary:",
        f"  Repository: {plan.repo_owner}/{plan.repo_name}",
        f"  Branch: {plan.base_branch} ({plan.base_commit})",
        f"  {checkout_action}: {plan.checkout.path}",
    ]
    for label in (plan.dispatch_label, plan.design_label):
        action = "Create label" if label.create else "Keep label"
        lines.append(f"  {action}: {label.name}")
    harness_name = "Claude Code" if plan.harness == "claude-code" else "Codex"
    lines.extend((f"  Team: {plan.team_name}", f"  Harness: {harness_name} ({plan.harness})",
                  "  Members: " + ", ".join(f"{slot.display_name} ({slot.role})" for slot in plan.roster)))
    supervisor = plan.supervisor
    if isinstance(supervisor, FirstSupervisor):
        lines.append("  New Supervisor" if supervisor.actor_id is None else f"  Existing Supervisor {supervisor.actor_id}")
        lines.append(f"  Permission mode: {supervisor.permission_mode}")
        if supervisor.session_id is not None:
            lines.append(f"  Session: {supervisor.session_id}")
        if supervisor.model is not None:
            lines.append(f"  Model: {supervisor.model}")
        if supervisor.effort is not None:
            lines.append(f"  Effort: {supervisor.effort}")
        worktree = supervisor.worktree
        action = "Use existing worktree" if worktree.existing else "Create worktree"
        branch = "existing branch" if worktree.branch_exists else "new branch"
        lines.append(f"  {action}: {worktree.path} ({branch} {worktree.branch})")
    else:
        lines.append(f"  Bind existing Supervisor {supervisor.actor_id} from team {supervisor.source_team_id} "
                     f"(session {supervisor.session_id})")
        lines.append("  Permission mode: current session")
    lines.extend(f"  Reuse recorded step: {record.step}" for record in plan.reused_records)
    lines.append("  Changes on this computer:")
    lines.extend(f"    {change.kind.replace('_', ' ').capitalize()}: {change.path}" for change in plan.computer_changes)
    if not plan.computer_changes:
        lines.append("    No additional changes.")
    lines.append(f"  Automatic work: team {'on' if plan.autonomy_enabled else 'off'}, "
                 f"repository scope {'on' if plan.scope.enabled else 'off'}.")
    lines.append("  Merge policy: a person merges.")  # The validated scope has the fixed human merge policy.
    print("\n".join(_visible(line) for line in lines))

def _preview(session: LocalSession, request: SetupRequest) -> SetupPlan | None:
    response = session.request("POST", f"{_SETUPS}/preview", json=request.model_dump(mode="json"),
                               timeout=_LONG_REQUEST_LIMIT)
    if not isinstance(response, dict) or response.get("status") not in _CHECK_STATES:
        raise LocalSessionError("The controller returned an unclear setup preview.")
    checks = response.get("checks")
    if not isinstance(checks, dict) or not checks:
        raise LocalSessionError("The controller returned incomplete setup checks.")
    print("Setup checks:")
    statuses = []
    for name, check in checks.items():
        if (not isinstance(check, dict) or check.get("status") not in _CHECK_STATES
                or not isinstance(check.get("remedy"), str)):
            raise LocalSessionError("The controller returned incomplete setup checks.")
        statuses.append(check["status"])
        label = _HARNESS_CHECK_NAMES.get(name, name.replace("_", " "))
        print(f"  {_visible(label)}: {check['status']}. {_visible(check['remedy'])}")
    if response["status"] in {"blocked", "unknown"} or any(status in {"blocked", "unknown"} for status in statuses):
        print("Setup cannot start. Follow the instructions above and preview again.")
        return None
    deferred = response.get("deferred")
    if not isinstance(deferred, list) or not all(isinstance(item, str) for item in deferred):
        raise LocalSessionError("The controller returned incomplete setup checks.")
    if deferred:
        print("Checks after the clone: " + ", ".join(_visible(item.replace("_", " ")) for item in deferred))
    try:
        plan = SetupPlan.model_validate_json(json.dumps(response.get("plan")))
    except (ValidationError, ValueError, TypeError):
        raise LocalSessionError("The controller returned an incomplete setup plan.") from None
    if response.get("plan_hash") != plan_hash(plan):
        raise LocalSessionError("The setup plan and its full hash do not match. Preview again.")
    print("Full setup plan:")
    print(json.dumps(plan.model_dump(mode="json"), indent=2))
    print("Plan hash:", plan_hash(plan))
    _show_setup_summary(plan)
    return plan


def _setup_id(response) -> str:
    try:
        value = response["setup_id"]
        if response["status"] == "running" and isinstance(value, str) and str(UUID(value)) == value:
            return value
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    raise LocalSessionError("Setup acceptance is unclear. Check the factory before another setup.")


def _wait_for_setup(session: LocalSession, setup_id: str, digest: str) -> dict | None:
    seen = 0
    while True:
        state = session.request("GET", f"{_SETUPS}/{setup_id}", timeout=_STATE_REQUEST_LIMIT)
        if (not isinstance(state, dict) or state.get("setup_id") != setup_id or state.get("plan_hash") != digest
                or state.get("status") not in ("running", "completed", "failed", "interrupted")):
            raise LocalSessionError("Setup state is unclear. Check the factory before another setup.")
        steps = state.get("completed_steps")
        if (not isinstance(steps, list) or not seen <= len(steps) <= len(_STEPS) or not steps
                or tuple(steps) != _STEPS[:len(steps)] or state.get("last_step") != steps[-1]):
            raise LocalSessionError("Setup progress is unclear. Check the factory before another setup.")
        for message in _STEP_TEXT[seen:len(steps)]:
            print(message)
        seen = len(steps)
        if state["status"] == "running":
            if seen == len(_STEPS):
                raise LocalSessionError("Setup progress is unclear. Check the factory before another setup.")
            time.sleep(2)
            continue
        if (state["status"] == "completed" and tuple(steps) == _STEPS and state.get("error_code") is None
                and all(type(state.get(field)) is int and state[field] > 0
                        for field in ("team_id", "leader_slot_id", "scope_id", "actor_id"))):
            return state
        code = state.get("error_code")
        reason = SAFE_ERROR_MESSAGES.get(code) if isinstance(code, str) else None
        print(f"Setup stopped ({state['status']}). {reason or 'Review its state before another preview.'}")
        return None


def _launch_agents(session: LocalSession, team_id: int) -> int:
    path = f"/agent-teams/presets/{team_id}"
    options = dict(_LAUNCH_OPTIONS)
    try:
        raw = session.request("POST", path + "/plan-launch", json=options, timeout=_LONG_REQUEST_LIMIT)
        plan = AgentTeamLaunchPlan.model_validate_json(json.dumps(raw), strict=True)
        if (plan.preset_id != team_id or not re.fullmatch(r"[a-f0-9]{64}", plan.plan_hash) or not plan.items
                or len({item.slot_id for item in plan.items}) != len(plan.items)
                or any(not {"reasons", "warnings"} <= item.model_fields_set for item in plan.items)):
            raise ValueError
    except (ValidationError, ValueError, TypeError):
        raise LocalSessionError("The launch plan is unclear. Review Teams before starting agents.") from None
    print("Agent launch plan:")
    for item in plan.items:
        print(f"  {_visible(item.slot_name)} ({_visible(item.provider)}): {item.action} ({_visible(item.status)})")
        print(f"    Checkout: {_visible(item.repo_path)}")
        if item.model:
            print(f"    Model: {_visible(item.model)}")
        if item.reasoning_effort:
            print(f"    Effort: {_visible(item.reasoning_effort)}")
        for reason in item.reasons:
            print(f"    {_visible(reason)}")
        for warning in item.warnings:
            print(f"    Warning: {_visible(warning)}")
        if item.matching_session:
            session_name = item.matching_session.get("session_name")
            if isinstance(session_name, str) and session_name.isprintable():
                print(f"    Session: {session_name}")
    print("Launch plan hash:", plan.plan_hash)
    if not plan.can_launch or any(item.action in {"blocked", "adopt"} or item.status not in {"ready", "skipped"}
                                  for item in plan.items):
        print("The launch plan is blocked. Review Teams before starting agents.")
        return 2
    if input("Start these agents now? Type yes to continue: ") != "yes":
        print("Agent launch canceled.")
        return 0
    try:
        raw = session.request("POST", path + "/launch", json=options | {"confirm_plan_hash": plan.plan_hash},
                              timeout=_LONG_REQUEST_LIMIT)
        result = AgentTeamLaunchResult.model_validate_json(json.dumps(raw), strict=True)
        if (result.preset_id != team_id or result.plan_hash != plan.plan_hash or result.launch_id <= 0
                or result.status not in {"completed", "completed_with_errors"}
                or [(item.slot_id, item.action) for item in result.items] !=
                   [(item.slot_id, item.action) for item in plan.items]):
            raise ValueError
    except LocalSessionError as exc:
        if exc.code == "plan_conflict" and exc.proven_non_write:
            print("The launch plan changed. Review it before starting agents.", file=sys.stderr)
        else:
            print(f"The launch result is unclear. {exc} Check Teams before another launch.", file=sys.stderr)
        return 2
    except (ValidationError, ValueError, TypeError):
        print("The launch result is unclear. Check Teams before another launch.", file=sys.stderr)
        return 2
    print("Agent launch result:")
    for result_item in result.items:
        print(f"  {_visible(result_item.slot_name)}: {result_item.status.replace('_', ' ')}")
    if result.status == "completed_with_errors" or any(item.status == "failed" for item in result.items):
        print("Some agents did not start or have an unclear result. Review Teams before another launch.")
        return 2
    return 0


def _run(session: LocalSession, request: SetupRequest, dry_run: bool) -> int:
    plan = _preview(session, request)
    if plan is None:
        return 2
    if dry_run:
        print("Dry run. Setup did not start.")
        return 0
    if input("Apply this setup plan? Type yes to continue: ") != "yes":
        print("Setup canceled.")
        return 0
    digest = plan_hash(plan)
    answer = session.request("POST", _SETUPS, json={"request": request.model_dump(mode="json"), "plan_hash": digest},
                             timeout=_LONG_REQUEST_LIMIT)
    setup_id = _setup_id(answer)
    print("Setup id:", setup_id)
    state = _wait_for_setup(session, setup_id, digest)
    if state is None:
        return 2
    print("Setup completed. Automatic work is off.")
    try:
        return _launch_agents(session, state["team_id"])
    finally:
        print("Open Supervisor in the factory web app.")
        print("To turn automatic work on, open Teams > Autonomy. Review and enable the team and its repository scope.")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="synth-city setup", description="Set up a GitHub repository, a team and a Supervisor.",
                     epilog="Making a local sign-in code cancels an older unused code, also in a dry run.")
    parser.add_argument("--repo", metavar="OWNER/NAME")
    parser.add_argument("--harness", choices=("claude-code", "codex-cli"))
    parser.add_argument("--builders", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--path", metavar="DIR", help="Existing primary checkout. Default: the factory's own place.")
    parser.add_argument("--team", metavar="NAME", help="Default: the repository name.")
    parser.add_argument("--dry-run", action="store_true", help="Show the plan. Start no setup or agents.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 3
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Setup needs an interactive terminal. Run it without a pipe or redirect.", file=sys.stderr)
        return 3
    try:
        request = _request(args)
    except (ValidationError, ValueError, OSError, RuntimeError):
        print("Invalid setup input. Check the repository, harness, builder count, path and team name.", file=sys.stderr)
        return 3
    except (KeyboardInterrupt, EOFError):
        print("Setup canceled.")
        return 0
    try:
        with local_session() as session:
            return _run(session, request, args.dry_run)
    except LocalSessionError as exc:
        print(f"{exc.code}: {exc}" if exc.code else str(exc), file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):
            print(note, file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("Stopped waiting. Check the factory before another setup or launch.", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - command failures can contain credentials
        print("The command could not finish. Check the factory before another setup or launch.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
