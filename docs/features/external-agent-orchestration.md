# External Agent Orchestration

Albiex Synth City exposes a local Agent Mail API for tools such as OpenClaw or an external Supervisor to coordinate installed agents without pretending to be a repo agent or a UI user.

This API is for same-machine automation. It does not replace Agent Teams preset launch APIs, and it does not add a new wake path for non-tmux agent sessions.

## Setup

An admin registers an external actor on the factory's computer: open **Agent Mail → External actors** and select **Register an outside tool**. An administrator script can do the same with the emergency key in `X-Synth-City-Operator-Token`, from the same machine only. Rotating an existing `actor_key` is always a Director action and refuses Mail sessions:

```bash
curl -s http://127.0.0.1:8000/api/v1/external/agent-mail/actors \
  -H "X-Synth-City-Operator-Token: $SYNTH_CITY_OPERATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "actor_key": "openclaw",
    "display_name": "OpenClaw",
    "kind": "external_tool",
    "description": "Local validation and orchestration agent"
  }'
```

Store the returned `token` in a `0600` file (never in shell history on a shared shell) and send it as a bearer token:

```bash
export SYNTH_CITY_API='http://127.0.0.1:8000/api/v1'
# Read SYNTH_CITY_EXTERNAL_ACTOR_TOKEN from your secret file
```

Registration with the emergency key is loopback-only (`127.0.0.1`, `::1`, `localhost`). A signed-in user can also provision a tab credential for their own account. External Agent Mail sends use `Authorization: Bearer ...`.

## Manage External Actors (UI and API)

- **In the UI:** open **Agent Mail → External actors** (`/agent-mail/external-actors`, a signed-in admin or the emergency key) to list external actors and **Rotate**, **Revoke**, or **Restore** their tokens (rotated tokens are shown once).
- **Via API:** `GET /api/v1/external/agent-mail/actors` (admin), `GET /api/v1/external/agent-mail/actors/me` (bearer token), and the admin actions `POST /api/v1/external/agent-mail/actors/{actor_id}/{rotate,revoke,restore}`.

## Discover Participants

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/members" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN"
```

The response lists participants from the teams currently bound to the external actor as Supervisor. An actor without team bindings receives an empty list. Each participant entry includes its repo, role, charter, connection status, inbox load, `wake_state`, `wake_methods`, and current Agent Team preset and slot.

Wake states mean:

- `wakeable`: Synth City has a visible wake path (tmux-observed sessions across supported harnesses through Agent Bridge).
- `delivered_waiting`: the message can be stored and read through Agent Mail, but Synth City cannot wake the visible session.
- `offline`: no live session is available.

## Send A Direct Message

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/messages" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "recipient_member_id": 2,
    "subject": "Validation note",
    "body_markdown": "Please check your local test result when you are next active."
  }'
```

The response includes the stored message, receipt recipients, aggregate `delivery_state`, and per-recipient wake results.

## Request Context And Poll

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/context-requests" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "recipient_member_id": 2,
    "subject": "Need API ownership context",
    "body_markdown": "Which module owns the Agent Mail delivery path?",
    "why_needed": "OpenClaw is validating a cross-repo change.",
    "files_or_symbols": ["backend/app/services/agent_mail_service.py"]
  }'
```

Poll the request:

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/requests/17/status" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN"
```

Or wait briefly with bounded local long-polling:

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/requests/17/wait?timeout_seconds=20" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN"
```

After consuming an answer, an external actor can acknowledge its own request:

```bash
curl -s -X POST "$SYNTH_CITY_API/external/agent-mail/requests/17/ack" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN"
```

## Handoffs, Broadcasts and Supervisor Endpoints

Create a handoff:

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/handoffs" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "recipient_member_id": 2,
    "subject": "Take over deploy check",
    "body_markdown": "Please continue from the failed deploy step.",
    "files": ["infra/deploy.yaml"],
    "next_steps": ["Inspect the failing job", "Reply with the owner and likely fix"]
  }'
```

Broadcast to one repository's members by its `repo_id` from the members response:

```bash
curl -s "$SYNTH_CITY_API/external/agent-mail/broadcasts" \
  -H "Authorization: Bearer $SYNTH_CITY_EXTERNAL_ACTOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "audience_type": "repository",
    "audience_id": "repo-id-from-members-response",
    "subject": "Validation run started",
    "body_markdown": "OpenClaw has started a local validation pass."
  }'
```

The broadcast endpoint also accepts `team_preset` or `work_item` with the corresponding ID. It does not accept `operator_global`; all-member maintenance notices require operator authorization. Requests without an explicit audience are rejected.

A Supervisor credential can send only within its current team bindings, including direct sends and replies. A repository broadcast spanning an unbound team is refused in full, and an explicit team or work-item target requires a binding even when nobody would receive it. A scope refusal includes no recipient details.

A browser actor uses its recorded user's current role and team Director assignments. Admins may send to any team. Members may send to the teams they direct. Account removal or bootstrap unclaim retires the old tab credential. A new admission provisions a separate tab actor.

Additional bearer-authenticated endpoints support bound Supervisor and thread workflows:
- `GET /api/v1/external/agent-mail/supervisor-inbox` and `POST /api/v1/external/agent-mail/supervisor-checkin` (see [Supervisor guide](/guide/supervisor-guide))
- `GET /api/v1/external/agent-mail/threads/{message_id}` and `POST /api/v1/external/agent-mail/threads/{message_id}/replies`
- `POST /api/v1/external/agent-mail/requests/{message_id}/actor-ack`
- `PUT /api/v1/external/agent-mail/work-items/{work_item_id}/difficulty`
- `POST /api/v1/external/agent-mail/campaign-summaries/{request_id}`

## Agent Teams Integration

External tools should use the existing Agent Teams API to launch or reuse a saved roster. Listing presets needs a signed-in person, the emergency key or an agent's Mail session.

- **Planning (`plan-launch`)** accepts a signed-in Director of the team, the emergency key (`X-Synth-City-Operator-Token`) or a qualifying authenticated Mail session token (`X-Synth-City-Session-Token`, from MCP, with a connected mailbox; otherwise `403 authenticated_mcp_session_required`). When both headers are sent, a non-empty session header is authenticated first.
- **Launching (`launch`)** is a **Director action**: it requires a signed-in Director of the team or `X-Synth-City-Operator-Token`, and always refuses Mail sessions (`403 director_action_not_via_mail`).

The external Agent Mail bearer token above does not authorize team planning or launch. Use the Director key only from an operator-controlled tool; do not export it into an agent environment.

```bash
curl -s "$SYNTH_CITY_API/agent-teams/presets" \
  -H "X-Synth-City-Operator-Token: $SYNTH_CITY_OPERATOR_TOKEN"
curl -s -X POST "$SYNTH_CITY_API/agent-teams/presets/3/plan-launch" \
  -H "X-Synth-City-Operator-Token: $SYNTH_CITY_OPERATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"requested_by": "OpenClaw"}'
```

After reviewing the plan, launch with the returned plan hash:

```bash
curl -s -X POST "$SYNTH_CITY_API/agent-teams/presets/3/launch" \
  -H "X-Synth-City-Operator-Token: $SYNTH_CITY_OPERATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "requested_by": "OpenClaw",
    "confirm_plan_hash": "returned-plan-hash"
  }'
```

A stale plan returns `409` with the current plan. Skip-plan-confirmation, adoption, and launch overrides are also Director-only.

Once agents register through Agent Mail, use `/external/agent-mail/members` to discover their participant/member ids, then send context requests or handoffs through the external Agent Mail endpoints.

### Same-Repo Role Routing

External orchestrators should launch same-repo multi-agent workflows through Agent Teams before sending Agent Mail requests. For example, a planner/reviewer workflow should use two slots that point at the same repository:

- `Planner`: creates or revises the plan
- `Reviewer`: reviews the plan and replies with feedback

After launch, discover participants with `/external/agent-mail/members` and route by the returned slot participant ids. Do not rely on manually started same-repo sessions for role-based routing: they cannot register for Agent Mail, and they can appear as a single repo-level participant.

If `wake_state` is `wakeable`, Synth City can nudge the visible `tmux` session when mail arrives. If it is `delivered_waiting`, the message is stored but the recipient must poll or reach a hook boundary.

## Safeguards

- External actor tokens are distinct from Agent Mail members and are shown by name in the Agent Mail UI.
- Non-tmux sessions return `delivered_waiting`; they are not falsely reported as woken.
- Per-actor message rate limits return `429` with a `Retry-After` header.
- This is a local trust boundary, not a general network authentication system.
