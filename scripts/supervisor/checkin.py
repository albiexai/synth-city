#!/usr/bin/env python3
"""One Supervisor check-in on existing product routes.

The script sends GET requests only and writes no file. The product's activity and summary reads can record native
observations and notices on the server, as they do for the web page.

Each step prints `ok`, `attention` or `error` and one line of findings. One failed step does not stop the others.
An answer without the fields a step reports on is an error, never a success.
A Supervisor reads with its own authority: the token file of an external one, the pane of a managed one. It never uses
the operator token. A step that this authority cannot read prints `not available`, which is no error.
Exit code: 0 all ok, 1 attention, 2 a step or the setup failed. A token is never printed or written.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as common  # noqa: E402

INBOX_LIMIT = 50
FINISHED_ACTIONS = ("historical", "resolved")
SIGNIN_OFF = (409, "supervisor_identity_signin_required")  # The controller's answer to a pane.
NO_INBOX = ("detail", "skip inbox: skipped, give --supervisor-token-file to read the supervisor inbox")
NO_AUTHORITY = "give --supervisor-token-file, or run it in the pane of a managed Supervisor"


def parse_time(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def need(ok, what):
    if not ok:
        raise common.StepError(f"the answer has no valid {what}")


def is_list_of_objects(value):
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def health(data, args):
    need(isinstance(data, dict) and isinstance(data.get("status"), str) and isinstance(data.get("health"), str)
         and "open_findings" in data and (data["open_findings"] is None or is_count(data["open_findings"]))
         and isinstance(data.get("reasons"), list),
         "status, health and findings count")
    parts = [f"status {data.get('status')}", f"health {data.get('health')}",
             "unknown open findings" if data["open_findings"] is None else f"{data['open_findings']} open findings"]
    if data.get("reasons"):
        parts.append("reasons " + ", ".join(common.clean(r, 40) for r in data["reasons"]))
    bad = data["status"] != "ok" or data["health"] != "ok" or data["open_findings"] is None
    return [("attention" if bad else "ok", ", ".join(parts))]


def summary(data, args):
    need(isinstance(data, dict) and "hold_code" in data and isinstance(data["hold_code"], (str, type(None)))
         and isinstance(data.get("coverage_complete"), bool)
         and is_list_of_objects(data.get("attention")) and is_list_of_objects(data.get("human_actions"))
         and is_list_of_objects(data.get("required_ci_unreadable"))
         and "supervisor_observation" in data and isinstance(data["supervisor_observation"], (dict, type(None))),
         "hold, coverage, attention, human actions, unreadable CI and supervisor observation")
    found = []
    if data.get("hold_code"):
        found.append(f"hold {common.clean(data['hold_code'], 40)}")
    for item in data.get("attention") or []:
        found.append(f"attention {common.clean(item.get('code'), 40)}" + (f" #{item['issue_number']}" if item.get("issue_number") else ""))
    ready, stale, blocked = [], [], []
    for item in data["human_actions"]:
        state = item.get("state")
        if state in FINISHED_ACTIONS:
            continue
        label = f"{common.clean(item.get('kind'), 40)} #{common.clean(item.get('issue_number'), 20)}"
        # Only a request with a current assessment is "act now". An old or unknown assessment is "stale". Every other
        # state waits on something else.
        if state == "requested":
            (ready if item.get("assessment_current") is True else stale).append(label)
        else:
            blocked.append(f"{label} {common.clean(state, 40)}")
    if ready:
        found.append("human action, act now: " + ", ".join(ready))
    if stale:
        found.append("human action, stale: " + ", ".join(stale))
    if blocked:
        found.append("human action, blocked: " + ", ".join(blocked))
    for item in data.get("required_ci_unreadable") or []:
        found.append(f"required CI unreadable #{item.get('issue_number')}")
    if data.get("coverage_complete") is False:
        found.append("coverage incomplete")
    status = (data.get("supervisor_observation") or {}).get("status")
    if status in ("late", "absent"):
        found.append(f"supervisor check-in {status}")
    return [("attention", "; ".join(found))] if found else [("ok", "no hold, no attention, no human action, coverage complete")]


def activity(data, args):
    need(isinstance(data, dict) and isinstance(data.get("slots"), list), "member list")
    reference = parse_time(data.get("checked_at"))
    need(reference is not None, "check time")
    found = []
    for slot in data.get("slots") or []:
        name = f"slot {slot.get('slot_id')}"
        state = slot.get("state")
        if state not in ("working", "idle"):
            found.append(f"{name} {common.clean(state, 40)}")
        elif state == "idle":
            since = parse_time(slot.get("observed_at"))
            minutes = int((reference - since).total_seconds() // 60) if since else None
            if minutes is None:
                found.append(f"{name} idle, time unknown")
            elif minutes > args.idle_minutes:
                found.append(f"{name} idle {minutes} min")
        wait = slot.get("waiting_input")
        if wait:
            found.append(f"{name} waiting for input ({common.clean(wait.get('reason'), 40)})")
    return [("attention", "; ".join(found))] if found else [("ok", f"{len(data.get('slots') or [])} members, none stopped, waiting or idle over {args.idle_minutes} min")]


def overview(data, args):
    counts = data.get("counts") if isinstance(data, dict) else None
    need(isinstance(counts, dict) and is_count(counts.get("total")) and is_count(counts.get("attention")), "counts")
    needing = counts["attention"]
    text = f"{needing} of {counts['total']} work items need attention"
    return [("attention" if needing else "ok", text)]


def inbox(messages, args):
    # A row without a valid id cannot be counted, so the page has no confirmed cursor: refuse it whole.
    need(isinstance(messages, list) and all(isinstance(m, dict) and is_count(m.get("id")) for m in messages), "message ids")
    seen = messages
    fresh = [m for m in seen if m["id"] > args.since_id]
    highest = max([args.since_id, *(m["id"] for m in fresh)])
    # The route gives the newest INBOX_LIMIT messages. A full page that stays above the saved id may hide older ones.
    limited = len(messages) >= INBOX_LIMIT and bool(seen) and min(m["id"] for m in seen) > args.since_id
    text = f"{len(fresh)} new messages since id {args.since_id}"
    lines = [("attention" if fresh else "ok", text + (", the newest page only; earlier messages may be missing" if limited else ""))]
    lines += [("detail", f"  {m['id']} from {common.clean(m.get('sender_name'), 60)}: {common.clean(m.get('subject'))}")
              for m in sorted(fresh, key=lambda m: m["id"])]
    cursor = f"highest inbox id seen: {highest} (not a confirmed cursor)" if limited else f"highest inbox id: {highest}"
    return lines + [("detail", cursor)]


def parser():
    ap = argparse.ArgumentParser(description="One Supervisor check-in on existing product routes. Reads only.")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000", help="product address; plain http only for loopback")
    ap.add_argument("--preset", type=int, required=True, help="team preset id")
    ap.add_argument("--supervisor-token-file", help="file (mode 600) with the external actor token, for the summary and the inbox")
    ap.add_argument("--prompt-operator-token", action="store_true", help="for a person: ask for the operator token and run every step")
    ap.add_argument("--since-id", type=int, default=0, help="show inbox messages above this id")
    ap.add_argument("--idle-minutes", type=int, default=20, help="report a member idle longer than this")
    return ap


def credentials(operator, supervisor, session):
    """The headers of each step: one credential at most, and none where the controller does not accept it."""
    person = {common.OPERATOR_HEADER: operator} if operator else {}
    pane = {common.SESSION_HEADER: session} if session else {}
    own = {"Authorization": f"Bearer {supervisor}"} if supervisor else pane
    return {"health": person, "summary": person or own, "activity": person or pane, "overview": person, "inbox": own}


def running(data, args):
    need(isinstance(data, dict) and data.get("status") == "running", "status")
    return [("ok", "the controller is running; the details need the operator token")]


def step(client, name, path, headers, params, read, args):
    """The lines of one step. A failed read, or an answer that the step cannot use, is an error."""
    try:
        return read(client.get(path, headers, params), args)
    except common.StepError as error:
        if name == "inbox" and common.SESSION_HEADER in headers and (error.status, error.reason) == SIGNIN_OFF:
            return [NO_INBOX]  # The pane is from before sign-in was switched off.
        if error.status != 401 or headers:
            return [("error", str(error))]
    except (AttributeError, TypeError, ValueError, KeyError):
        return [("error", "the answer has an unexpected shape")]
    # The step needs sign-in and was asked without a credential.
    if path == "/api/v1/health":
        return step(client, name, "/health", {}, None, running, args)  # Open to everyone.
    if name in ("activity", "overview"):
        return [("detail", f"not available: {name}")]
    return [("error", f"HTTP 401: {NO_AUTHORITY}")]  # Every authority reads the summary: without it nothing was seen.


def run(argv, env=None, stdout=None, stderr=None, prompt=common.hidden_prompt):
    env, stdout, stderr = os.environ if env is None else env, stdout or sys.stdout, stderr or sys.stderr
    try:
        args = parser().parse_args(argv)
    except SystemExit as stop:
        return int(stop.code or 0)
    redact = common.Redactor()
    try:
        base = common.check_base_url(args.base_url)
        supervisor = common.read_token_file(args.supervisor_token_file) if args.supervisor_token_file else None
        session = None if supervisor else common.supervisor_session(env)
        operator = common.operator_token(args.prompt_operator_token, prompt)
    except common.ConfigError as error:
        print(f"error: {error}", file=stderr)
        return 2
    redact = common.Redactor(operator, supervisor)
    client = common.Client(base, redact)
    headers = credentials(operator, supervisor, session)
    prefix = f"/api/v1/agent-teams/presets/{args.preset}"
    steps = [("health", "/api/v1/health", None, health),
             ("summary", f"{prefix}/summary", None, summary),
             ("activity", f"{prefix}/activity", None, activity),
             ("overview", "/api/v1/factory/overview", {"team_id": args.preset}, overview)]
    if headers["inbox"]:
        steps.append(("inbox", "/api/v1/external/agent-mail/supervisor-inbox", {"limit": INBOX_LIMIT}, inbox))
    worst = 0
    for name, path, params, read in steps:
        for level, text in step(client, name, path, headers[name], params, read, args):
            print(common.printable(redact(text if level == "detail" else f"{level} {name}: {text}")), file=stdout)
            worst = max(worst, {"attention": 1, "error": 2}.get(level, 0))
    if not headers["inbox"]:
        print(NO_INBOX[1], file=stdout)
    return worst


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
