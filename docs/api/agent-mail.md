# Agent Mail API

Durable local mailbox coordination in Albiex Synth City for all registered harnesses (Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI, Pi, Muse Code, Antigravity CLI, and isolated `oh-my-pi` trials) and trusted same-machine orchestration tools.

## Authentication

Admin and Settings authority mean a signed-in admin or the emergency key (`X-Synth-City-Operator-Token`). Team Director means a Director of the target team or the emergency key. See the [v4.5 API authority inventory](/api/v4.5-authority).

- **Key status:** `GET /api/v1/agent-mail/authentication-status` returns `{"director_key_configured": bool}` to a signed-in user or an eligible agent.
- **Read routes (`mail_read_session`):** a signed-in user and the emergency key read all Mail with `GET /team`, `GET /messages` and `GET /messages/{message_id}/thread`. An agent reads its own threads with `X-Synth-City-Session-Token`. External actors and Supervisors use `/external/agent-mail` instead. A request without a credential gets `401 signin_required`, also when no key is configured.
- **Member session writes (`require_mail_session`):** `POST /messages`, `/supervisor/messages`, `/preflight-request`, `/approval-requests`, `/decisions`, `/effort-extensions`, `/continuation-decisions`, `/required-check-watch`, `PUT /work-items/{work_item_id}/difficulty`, `POST /messages/{message_id}/read`, `POST /messages/{message_id}/ack`, and `GET /agent/inbox` require `X-Synth-City-Session-Token` (and derive the caller's member identity from that session).
- **Settings writes:** `PATCH /members/{member_id}`, `POST /install/*/apply` and `POST /install/*/uninstall` need Settings authority.
- **Install reads (`require_mail_install_operator`):** `GET /install/status` and `GET /install/snippets` are Admin reads.
- **Admin routes:** `POST /broadcasts`, `PATCH /sessions/{session_id}/wake-participation`, `GET /wake-attempts`, `POST /sessions/retire-dead-pane`, and `GET /external/agent-mail/actors`.
- **External actors:** `POST /external/agent-mail/actors` has three uses:
  - **A browser tab.** A signed-in user gets an actor for the tab. The server handles this before the loopback check.
  - **An outside tool, by a signed-in user.** The same request with `"register_external": true` registers a tool that belongs to this user. It must come from the factory's own computer (`403 local_request_required`), and the user must be an admin. Any other value than `true` or `false` returns `422 register_external_must_be_boolean`.
  - **An outside tool, with the emergency key.** The request must come from a loopback client. An existing `actor_key` gets a new token. If a request carries both a valid key and a user session, the key decides.
- **External actor credentials:** `POST /external/agent-mail/actors/{actor_id}/{revoke|rotate|restore}` need Admin authority through a direct access path. Operational `/external/agent-mail/*` routes require `Authorization: Bearer <token>`.

## Team And Messages

### List Team

```http
GET /api/v1/agent-mail/team?sync=true
```

Returns Agent Mail participants, grouped by durable member identity. Set `sync=false` to skip the Agent Bridge observation pass.

Each member includes the [shared `agent_status`](agent-teams.md#shared-agent-status).
External member reads and `synth_city_list_team` include this object.
Use it for online, activity, wake, and idle-duration displays.

Legacy `status`, `can_nudge`, `wake_methods`, and `wake_state` remain available.
Delivery receipts retain `delivered_waiting` when the agent must poll Mail.
That receipt does not mean the agent can be woken.
The shared status follows the existing wake target rules and changes no delivery behavior.

### Update Member

```http
PATCH /api/v1/agent-mail/members/{member_id}
```

Updates display name, role, or charter for a durable participant.

### Send Message

```http
POST /api/v1/agent-mail/messages
```

```json
{
  "kind": "context_request",
  "recipient_member_id": 2,
  "subject": "Need API context",
  "body_markdown": "Which service owns this route?",
  "payload": {
    "why_needed": "Another repo agent is implementing a caller.",
    "files_or_symbols": ["backend/app/services/agent_mail_service.py"]
  }
}
```

This route requires the caller's Agent Mail session token. Supported kinds are `message`, `context_request`, `handoff`, and `answer`. Direct messages create receipts for the recipient; a message without a recipient or thread is rejected rather than sent globally.

### Message Bound Supervisor

```http
POST /api/v1/agent-mail/supervisor/messages
X-Synth-City-Session-Token: {session_token}
```

```json
{
  "actor_id": 4,
  "subject": "Status update",
  "body_markdown": "Blocked on upstream dependency."
}
```

Sends a message from an authenticated team member session to the team's currently bound Supervisor external actor (`actor_id` positive integer, optional `subject`, `body_markdown` 1–12000 chars; unknown fields forbidden). Lease tokens are redacted from the returned `MailMessageResponse`. Returns `403 supervisor_address_not_bound` if `actor_id` is not bound to the caller's team.

### Send An Operator-Global Broadcast

```http
POST /api/v1/agent-mail/broadcasts
X-Synth-City-Operator-Token: <operator token>
```

```json
{
  "audience_type": "operator_global",
  "audience_id": "global",
  "subject": "Maintenance notice",
  "body_markdown": "This notice is intentionally for every member."
}
```

Only a signed-in admin or the emergency key can request this explicit all-member audience. Agent session and external-actor tokens cannot use it.

### List Root Messages

```http
GET /api/v1/agent-mail/messages
```

Returns root messages for the Requests tab and thread browser.

### Get Thread

```http
GET /api/v1/agent-mail/messages/{message_id}/thread?member_id={member_id}
```

Returns a root message and its replies. `member_id` is optional and is used when the UI needs recipient-specific receipt state.

### Mark Read And Acknowledge

```http
POST /api/v1/agent-mail/messages/{message_id}/read
POST /api/v1/agent-mail/messages/{message_id}/ack
X-Synth-City-Session-Token: {session_token}
```

Both endpoints require `X-Synth-City-Session-Token` (`require_mail_session`) and derive the acting member from that session. An optional body `{ "member_id": 2 }` is validated against the token holder (`403 member_not_token_holder` on mismatch). Acknowledging an answer or handoff closes the relevant request lifecycle state.

### Queue Inbox Check

```http
POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check
```

Requires **either** that member's `X-Synth-City-Session-Token` (normal non-forced wake for that member only; `force: true` returns `403 wake_force_operator_only` and another member returns `403 wake_member_forbidden`) **or** the user session of a Director of the member's team **or** `X-Synth-City-Operator-Token` (required for `force: true` with a `reason`). Sending a Mail token together with the key returns `400 wake_principal_ambiguous`; sending no credential returns `401 wake_auth_required`. Normal wakes require unread mail or a pending request; delivery targets one currently bound tmux pane or fails closed. Recent redacted attempts are available to admins through `GET /api/v1/agent-mail/wake-attempts`.

### Set Session Wake Participation

```http
PATCH /api/v1/agent-mail/sessions/{session_id}/wake-participation
X-Synth-City-Operator-Token: {operator_token}
```

This Admin-only endpoint opts one session in or out of Agent Mail wake attempts:

```json
{
  "wake_enabled": true,
  "reason": "operator_choice"
}
```

`reason` is required and must be a lowercase reason code (3–64 characters; letters, digits, and underscores). Other request fields are rejected. The response contains only `session_id` and `wake_enabled`. This changes wake participation only; it does not reassign a member, team, or slot. Enabling requires a fresh authenticated MCP session bound to exactly one matching observed pane; multiple bindings to one pane are refused. Manually registered sessions are opted out by default, and a change of process, repository, provider, member, or team context clears a prior opt-in.

Wake participation changes are recorded in the Admin-only `GET /api/v1/agent-mail/wake-attempts` audit. The audit records the actor type, reason code, target session, and enabled/disabled result without capability tokens or message content.

### What a wake does in the terminal

A wake types its text and then presses Enter. For Claude Code and Codex the server reads the input box first.

| The box before the wake | What happens |
|---|---|
| Empty, also while the member works | The server types the text. It presses Enter when the box holds the whole text. |
| Only wake text of the server, once or several times | Nothing is typed. The server presses Enter once. |
| A person's text, a shell line (`!`), or an open question | Nothing is typed. `result` is `deferred`, `failure_code` is `wake_input_not_clear`. |
| Screen not recognised, or the capture fails | The server types and presses Enter after 1 second. It counts this in its log. |

When the box does not hold the whole text after 5 seconds, or holds other text too, no Enter is pressed. `result` is `unsent`, `failure_code` is `wake_text_unsent`, and the request answers `409 wake_transport_uncertain`. The server looks once more 15 seconds after the Enter. A wake whose text is still in the box then is also `unsent`. The re-wake and the notice about a silent member count `deferred` and `unsent` wakes.

"Wake text of the server" is the standard inbox text, or a text that this server process typed into that pane since it last read the box empty. After a restart only the standard inbox text counts. Spaces are not compared; any other difference is a person's text.

For every other harness the server cannot read the input box. It presses Enter 1 second after the text, and it does not see a person's draft there.

A member gets at most one automatic wake in 30 seconds. A wake that this cooldown holds back is recorded in the same audit with `result` `refused` and `reason_code` `cooldown`, followed by the receipts of the Mail that asked for it (`cooldown:7`). The next dispatch poll after the cooldown (60 seconds apart by default) sends one wake for all of them if:

- the member has not read all of that Mail (other unread Mail does not count), and its native state is known to be idle, without an open question;
- the wake follow-up is on for its team, and no HOLD, paused automation or observation pause applies.

Otherwise the wake waits for a later poll, without a time limit. An unknown native state also waits. A wake that the terminal refused is not repeated. If the server stopped in between, the audit decides: with only a `claimed` row, a later poll sends the wake after 5 minutes; with an `attempted` row as well, its outcome is unknown and it is not sent again. Without an active repository scope there is no poll, so nothing is sent later.

A late wake can find a box that refuses it (see the table above). The audit then has one `deferred` attempt. Later polls write nothing while the box stays so, and a poll that finds the box free sends the wake. The Leader and the Supervisor get the silent-member notice once, after the wake follow-up delay, if the member has no Mail action since that attempt and its native state is known to be idle from before it. The notice says that the box holds unsent input or shows an open question. When the harness itself reports an open question before the first attempt, the wake is not tried, so there is no notice.

### Retire Dead Pane

```http
POST /api/v1/agent-mail/sessions/retire-dead-pane
X-Synth-City-Operator-Token: {operator_token}
```

```json
{
  "pane_pid": 42100,
  "pane_proc_start": "18293401"
}
```

Admin-only cleanup endpoint that verifies via `/proc` that the pane process identified by `pane_pid` (positive integer) and `pane_proc_start` (digits-only process start ticks) is confirmed dead (`409 pane_not_confirmed_dead` otherwise), records the pane retirement, and closes any open `MailAgentSession` rows bound to that pane (`mailbox_status="offline"`, `wake_enabled=false`). Returns `{"retired_count": N}`.

## Agent-Facing Endpoints

Agents normally call these through the bundled MCP server:

```http
POST /api/v1/agent-mail/agent/register
POST /api/v1/agent-mail/agent/close
GET  /api/v1/agent-mail/agent/inbox?unread_only=false&mark_read=false&limit=50
POST /api/v1/agent-mail/hooks/session-start
POST /api/v1/agent-mail/hooks/user-prompt-submit
POST /api/v1/agent-mail/hooks/post-tool-use
POST /api/v1/agent-mail/hooks/pre-tool-use
POST /api/v1/agent-mail/hooks/session-end
POST /api/v1/agent-mail/hooks/input-wait
```

`GET /api/v1/agent-mail/agent/inbox` requires `X-Synth-City-Session-Token` (`require_mail_session`), derives `member_id` from the authenticated session, and accepts optional query parameters `unread_only` (default `false`), `mark_read` (default `false`), and `limit` (default `50`).

`POST /api/v1/agent-mail/hooks/session-start` and `POST /api/v1/agent-mail/hooks/user-prompt-submit` are session-token-gated for Mail context: when `X-Synth-City-Session-Token` authenticates a session they return Mail context, and without a valid session token they return only a generic inbox reminder (`Check your Albiex Synth City inbox.`).

Use the MCP tools from agent sessions instead of calling these directly unless you are debugging the integration.

### Pre-tool-use edit guard

`POST /api/v1/agent-mail/hooks/pre-tool-use` backs the Claude Code edit guard. The managed hook sends `tool_name`, `session_id`, `provider` and `team_slot_id`. The route answers one of three things: `{"guard": "allow"}`, a `hookSpecificOutput` with `permissionDecision: "deny"`, or `{"guard": "unavailable"}`. The hook accepts only those; any other answer is treated as unavailable.

The member is the one whose slot owns the tmux pane that the loopback request came from. That is the same kernel-verified pane binding that registration uses. The route never selects a member from a session key or from the claimed slot alone, because native hooks, MCP registration and this hook name sessions differently. A claimed slot that the pane does not confirm, or a pane with no binding, answers `unavailable`.

- It refuses only `Edit`, `Write`, `MultiEdit`, `NotebookEdit` and Mail tools that change state. `synth_city_check_inbox`, `synth_city_whoami` and the `get_`, `list_`, `render_` and `prepare_` tools are never refused.
- It refuses only while the calling member has an unread message that counts as a stop (see [Edit guard](../features/agent-mail.md#edit-guard-for-unread-stop-and-hold-mail)). Reading the message with `synth_city_check_inbox` lifts the refusal on the next call.
- Like `post-tool-use`, `session-end`, and `input-wait`, it is an unauthenticated loopback hook (unlike `session-start` and `user-prompt-submit`, which require a session token for Mail context), so the refusal reason names only the message id. It never carries the subject or body.
- A non-team event, an unguarded tool, or a slot that has not registered yet answers `allow`. A lookup failure or an unverifiable pane answers `unavailable`.

## Install Endpoints

```http
GET  /api/v1/agent-mail/install/status
GET  /api/v1/agent-mail/install/snippets
POST /api/v1/agent-mail/install/claude-code/apply
POST /api/v1/agent-mail/install/claude-code/uninstall
POST /api/v1/agent-mail/install/codex/apply
POST /api/v1/agent-mail/install/codex/uninstall
POST /api/v1/agent-mail/install/copilot/apply
POST /api/v1/agent-mail/install/copilot/uninstall
POST /api/v1/agent-mail/install/opencode/apply
POST /api/v1/agent-mail/install/opencode/uninstall
POST /api/v1/agent-mail/install/muse/apply
POST /api/v1/agent-mail/install/muse/uninstall
POST /api/v1/agent-mail/install/antigravity/apply
POST /api/v1/agent-mail/install/antigravity/uninstall
```

Install and uninstall endpoints mutate real user configuration and create best-effort backups before changes. Every `POST /install/*/apply` and `/uninstall` endpoint requires `{"confirmed": true}` in the JSON request body (`400` otherwise) and needs Settings authority. `GET /install/status` and `GET /install/snippets` are Admin reads.

## External Local Orchestration

Trusted same-machine tools use the external Agent Mail prefix:

```http
POST /api/v1/external/agent-mail/actors
GET  /api/v1/external/agent-mail/actors
POST /api/v1/external/agent-mail/actors/{actor_id}/revoke
POST /api/v1/external/agent-mail/actors/{actor_id}/rotate
POST /api/v1/external/agent-mail/actors/{actor_id}/restore
GET  /api/v1/external/agent-mail/actors/me
POST /api/v1/external/agent-mail/supervisor-checkin
GET  /api/v1/external/agent-mail/supervisor-inbox
GET  /api/v1/external/agent-mail/members
POST /api/v1/external/agent-mail/messages
POST /api/v1/external/agent-mail/broadcasts
POST /api/v1/external/agent-mail/context-requests
POST /api/v1/external/agent-mail/handoffs
POST /api/v1/external/agent-mail/threads/{message_id}/replies
GET  /api/v1/external/agent-mail/threads/{message_id}
GET  /api/v1/external/agent-mail/requests/{message_id}/status
GET  /api/v1/external/agent-mail/requests/{message_id}/wait
POST /api/v1/external/agent-mail/requests/{message_id}/ack
POST /api/v1/external/agent-mail/requests/{message_id}/actor-ack
PUT  /api/v1/external/agent-mail/work-items/{work_item_id}/difficulty
POST /api/v1/external/agent-mail/campaign-summaries/{request_id}
```

Actor registration with the emergency key is loopback-only. A verified user session can provision its own tab actor through the same endpoint. The server records the user and current admission from the verified session. Repeating a tab key within one admission rotates the existing credential. A different user or a new admission gets a separate actor and separate threads. External send endpoints require the actor's bearer token.

The external members endpoint returns participants from the teams currently bound to the bearer actor as Supervisor. An actor without current team bindings receives an empty list. An outside tool that is no team's Supervisor cannot send Mail either (403 `external_actor_send_forbidden`).

Once the factory records an actor's Supervisor binding, the actor can send messages, context requests, handoffs, replies and broadcasts only within its current bound teams. Removing its last binding ends its ability to send Mail. The upgrade records bindings that are active at migration time. Bindings removed earlier fall outside the backfill.

A repository broadcast is refused in full if any recipient is outside those teams. Team-preset and work-item broadcasts check their target team's binding even with an empty roster. A team-scope refusal returns 403 `supervisor_actor_not_bound` with no recipient details. An unresolvable target found while routing one of these sends returns the same refusal.

A tab actor follows the current authority of its recorded user. An active admin may send to any team. A member may send to teams where the member currently holds a Director assignment. The next send uses the updated role and assignments. A send outside the current scope returns 403 `external_actor_send_forbidden` with no recipient details. Account removal or bootstrap unclaim retires that admission's browser credentials. The earlier bearer tokens stay invalid after readmission or reclaim. A recorded Supervisor binding continues to limit the actor to its bound teams.

`GET /api/v1/external/agent-mail/actors` and `POST /api/v1/external/agent-mail/actors/{actor_id}/rotate`, `/revoke` and `/restore` require admin authority. `GET /api/v1/external/agent-mail/actors/unowned-supervisors` lists the Supervisors without an owner, and `PUT /api/v1/external/agent-mail/actors/{actor_id}/owner` with `{"user_id": N}` gives one an owner. Both need admin authority too. Operational external endpoints require `Authorization: Bearer <token>` and are intended for Albiex Synth City's local trust boundary, not internet-facing automation.

The bound Supervisor of a team uses `supervisor-checkin` and `supervisor-inbox`. A check-in has `preset_id`, `next_check_at` (a future time, at most 24 hours ahead) and an optional `note`. It returns the supervisor observation of the team. The inbox returns up to `limit` messages (default 50) for the bound actor, with lease values redacted. Any other actor gets 403 `supervisor_actor_not_bound`. A changed binding returns 409 `supervisor_binding_changed`, and another refused check-in returns 400 with its code. See [Teams](/features/agent-teams) for the binding.

A Supervisor that the factory started answers its owner's chat with the tool `synth_city_reply_to_owner`, which calls `POST /api/v1/conversation/replies`. Only its own terminal can call the route. Without any credential the answer is 401 `signin_required`. One other credential instead gets 403 `supervisor_session_required`, and a second credential next to the Supervisor's own gets 400 `supervisor_mixed_credentials`. The arguments are `body`, `kind` (`progress`, `final`, `unprompted` or `confirmation_request`), `idempotency_key`, and `reference`, the message that it answers. `action` and `target` belong to `confirmation_request`, which answers 409 `conversation_confirmation_off` while confirmation by chat is off. The route chooses the chat. The answer has `reply_reference`, `state` (`queued`, `sent` or `failed`), `parts_sent`, `parts_total` and `failure`. The same key with the same arguments never sends twice and reads the state again. With other arguments it is refused with 409 `conversation_key_reused`.

With `files`, a reply also sends up to 5 images (PNG, JPEG, GIF or WebP), PDF and text files: 10 MB each, 20 MB together. They are absolute paths, for `progress`, `final` and `unprompted`, and the text is still required. The tool reads the files as the user of the agent and sends them to the same route as `multipart/form-data`: one field `reply` with the JSON of the arguments and `files`, their number, then one field `file` for each, with its content type. The route takes `image/png`, `image/jpeg`, `image/gif`, `image/webp`, `application/pdf`, `text/plain`, `text/markdown`, `text/csv` and `application/json`. A path must end in `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.pdf`, `.txt`, `.md`, `.csv`, `.json` or `.log`, which is sent as `text/plain`. The tool refuses every other path with `conversation_file_wrong_type`. It refuses a PDF or text with `conversation_file_not_allowed` when, after links are resolved, the file or a folder on the way starts with a dot, or the name is one of a known credential file. In both cases it opens no file and asks nothing. A type that is missing, not in this list or not the one of the bytes gets 422 `conversation_file_wrong_type`. So does a web page that is sent as text. A text must be in UTF-8 (`conversation_file_not_utf8`), without control or hidden characters (`conversation_file_unsafe_characters`). The last part of a path must not be a link. When the tool cannot read a file any more, it asks only for the state of the key, with a JSON body that has only `idempotency_key`. A key that is not known gets 404 `conversation_file_unreadable`. When a file changed after a call without an answer, the repeat gets 409 `conversation_key_reused`. The tool then asks for the state of the key, and adds it as `data` to this error. Other errors of a call with files have only a code. Such a call can take 90 seconds. After an unknown result or 503 `conversation_files_busy`, repeat it with the same key, text and files: it never sends twice.

Before a Supervisor does what its owner confirmed, it claims the "yes" with the tool `synth_city_claim_confirmation`, which calls `POST /api/v1/conversation/confirmations/{reference}/claim`. The same callers are refused as for a reply. The reference is the one of the `confirmation_request`. The answer has `action`, `target` and `confirmed_at`. A "yes" can be claimed once, within 30 minutes. After that it ends, and the owner is told. Each start of the controller cancels every request that is not claimed, also one with a "yes". Until that is done, no "yes" can be claimed. Every refusal means that the Supervisor must not act: 404 `conversation_confirmation_missing`, or 409 `conversation_confirmation_open` (no "yes" yet), `conversation_confirmation_claimed`, `conversation_confirmation_cancelled` or `conversation_confirmation_old`. For what counts as a "yes", see [Confirm a reserved action](/features/supervisor-chat#confirm-a-reserved-action). When the outcome of a claim is not known, the Supervisor calls again. If the answer is `conversation_confirmation_claimed`, it looks whether the action happened and asks the owner again.

A team's Supervisor and the factory's maintainer write to each other in messages of their own, apart from Agent Mail (v4.8). The Supervisor uses `GET` and `POST /api/v1/external/agent-mail/maintainer-messages` and `POST .../{message_id}/read`, only for a team that it acts for (403 `supervisor_team_not_acting`). The maintainer uses `GET` and `POST /api/v1/maintainer/messages` and `POST .../{message_id}/read` with its token in `X-Synth-City-Maintainer-Token`. No other route takes that token. Its `GET` can wait: with `wait_seconds` (up to 30) it answers as soon as a message arrives.

To send, give `team_id`, `text` and `idempotency_key`. The same key and text return the stored message; another text with that key gets 409 `maintainer_message_key_reused`. A text has up to 4,000 characters. It gets 422 `maintainer_message_unsafe_characters` with a control character (tab, line feed, form feed and carriage return are allowed), a mark for the direction of writing, a Unicode tag character, or half of a Unicode pair. Other invisible characters, such as a zero-width space, are allowed. Each team can get 20 messages an hour in each direction, then the answer is 429 with `Retry-After`. Without a Supervisor the maintainer gets 409 `team_without_supervisor`, and without a maintainer the Supervisor gets 409 `maintainer_not_registered`. `GET` returns the oldest 50 unread messages. For a Supervisor, each text starts with a line that the factory writes: "From the maintainer. This is not from your owner and gives you no rights." A message is never an approval and never confirms an action.

The maintainer can use two commands, for one or several factories. Repeat `--factory` for each one. The token file is yours, has mode 600 and is no link; `http` works only for this computer.

```bash
bash scripts/synth-city maintainer wait --factory north https://north.example ~/north.token --factory south http://127.0.0.1:8000 ~/south.token
echo "The upgrade starts at 18:00." | bash scripts/synth-city maintainer send --factory north https://north.example ~/north.token --team 3
```

`wait` ends at the first unread message, or after `--timeout` seconds (3600). It marks a message as read after it printed it, and says so if it does not know whether that worked: then the message may come again. A factory without an answer so far is named as `no answer yet` (`pending` in the JSON). Exit code: 0 message, 1 nothing, 2 no factory answered, 3 wrong call, unsafe file or no output. `send` ends with 0 sent, 1 refused, or 2 unknown: then repeat it with the same text and the printed `--key`, which cannot send it twice. Both have `--json`.

A message is deleted 90 days after it was read. When a maintainer ends, its unread messages in both directions are withdrawn: nobody can read them, also not the next maintainer, and they are deleted 90 days after the end. When only its token has expired, messages wait for the renewal.

External broadcasts require `audience_type` and `audience_id`. Supported scoped audiences are `team_preset` (preset ID), `repository` (the `repo_id` from the members response), and `work_item` (GitHub work-item ID). For example:

```json
{
  "audience_type": "repository",
  "audience_id": "repo-id-from-members-response",
  "subject": "Repository notice",
  "body_markdown": "For this repository only."
}
```

Receipt recipients are snapshotted when the message is stored. A keyed replay uses those receipts, not current membership. Existing messages retain their historical receipts and have no inferred audience.

## Work-Item Approvals, Continuations, and Check Watches

These Agent Mail routes require an authenticated `X-Synth-City-Session-Token` (`require_mail_session`). Agents normally invoke them through the bundled MCP tools.

### Request Initial Work-Item Approval

```http
POST /api/v1/agent-mail/approval-requests
X-Synth-City-Session-Token: {session_token}
```

```json
{
  "work_item_id": 193,
  "dispatch_nonce": "...",
  "summary": "Implement the requested fix within the planned files.",
  "plan_metadata": {
    "allowed_paths": ["backend/app/services/example.py"],
    "estimate_active_minutes": { "low": 20, "high": 40 }
  }
}
```

Submits the owner's initial plan for Leader approval (`summary` 1–12000 chars; requires a current bound session). Returns `GithubApprovalRequestResponse` and best-effort nudges the Leader when `status` is `pending`. Retries once on transient SQLite lock contention and returns `503 approval_database_busy` with `Retry-After: 1` if the database remains locked.

### Decide a Continuation or Scope Amendment Request

```http
POST /api/v1/agent-mail/continuation-decisions
X-Synth-City-Session-Token: {session_token}
```

```json
{
  "approval_request_id": 88,
  "work_item_id": 193,
  "dispatch_nonce": "...",
  "decision": "approved",
  "reason": "Scoped paths and verification commands match the failure evidence."
}
```

Records the authenticated Leader's `approved` or `rejected` decision on a pending continuation or work-item scope amendment request and delivers the decision Mail message (`MailMessageResponse`). Returns `404 work_item_not_found` if absent or `409 stale_nonce` if `dispatch_nonce` does not match.

### Register a Required-Check Watch

```http
POST /api/v1/agent-mail/required-check-watch
X-Synth-City-Session-Token: {session_token}
```

```json
{
  "work_item_id": 193,
  "dispatch_nonce": "...",
  "scope_revision": 1,
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "reviewer_member_id": 7
}
```

Registers a required-check watch for the exact 40-character lowercase `head_sha` and assigns an independent reviewer (`reviewer_member_id`, nullable positive integer) using a current session (`extra="forbid"`). Returns `403` on permission failures, or `409` with one of `full_head_required`, `stale_check_watch_context`, `named_required_checks_required`, `current_pr_head_required`, `check_watch_policy_changed`, `reviewer_not_current_team_member`, `settled_head_amendment_required`, or `check_watch_unavailable`.

## Reroute a pending initial plan

The designated Leader can send a `rejected` decision with `reassign_to_slot_id` through
`synth_city_approve_work_item` or `POST /api/v1/agent-mail/decisions`. Supply the current
approval request ID, dispatch nonce, and reason. Choose a different enabled build slot on
the same team whose capability tier covers the issue's current difficulty.

The decision, next approval round, and audited handoff are recorded together. A busy target
uses the normal handoff queue. The target accepts before taking ownership and submits its
own plan for approval. The current workspace and lease stay with the item. A refusal,
including a lower-tier target, a paused dispatch, a HOLD, or an exhausted approval round,
leaves the request pending and ownership unchanged.

## Check a request before submitting it

`POST /api/v1/agent-mail/preflight-request` (MCP tool `synth_city_preflight_request`) reports every mechanical problem of a plan, work item scope amendment or continuation request. It is read-only: it creates no request, Mail, nudge or audit row. It needs the owner's member session, and only the item's owner may ask (`403 not_item_owner` otherwise).

```json
{
  "kind": "continuation",
  "work_item_id": 193,
  "dispatch_nonce": "...",
  "summary": "Apply the approved bounded fix",
  "phase": "implementation",
  "execution_target": "workspace",
  "allowed_paths": ["src/a.py"],
  "allowed_actions": ["push_pr_head", "request_verification"],
  "allowed_commands": ["pytest -q"],
  "prohibited_actions": [],
  "max_failed_heads": 1,
  "tool_fallbacks": {},
  "estimate_active_minutes": {"low": 20, "high": 40}
}
```

`kind` is `initial_plan` (send `summary` and `plan_metadata`), `scope_amendment` or `continuation`. `lease_token` is optional and is checked, never echoed. The answer is `{"passed": bool, "problems": [...], "warnings": [...]}`. Each entry has a `code`, a `field` and a `message`. All problems are listed at once, so one call replaces a round trip per rejection.

Rules, each with a code the server also uses:

- **Phase and actions:** `continuation_phase_invalid`; an amendment must be implementation (`amendment_diagnostic_restoration_required`); `execution_target_invalid`; unknown actions (`allowed_actions_invalid`); an implementation needs `push_pr_head` and `request_verification` (`implementation_completion_actions_required`); a diagnostic needs `revert_diagnostic_changes` (`diagnostic_revert_required`) and, when hosted-only, no local build command; `install_hosted_ci_tool` and `tool_fallbacks` go together (`hosted_tool_fallback_required`, `tool_fallbacks_invalid`, `hosted_tool_target_required`).
- **Paths:** repo-relative, no `..`, absolute paths, backslashes or globs (`allowed_paths_invalid`, `allowed_paths_required`). An amendment names closed files (`amendment_closed_file_paths_required`). Preflight lists omitted companion paths in `companion_paths_added`. The repository’s `max_companion_paths` setting, which defaults to 32, limits companions separately and returns `continuation_path_limit_exceeded` on overflow. The named-path limit and cumulative added-path cap count named paths. The amendment’s digest-verified trailer records which paths count as companions.
- **Submit schema:** the limits the real submit routes enforce with a 422 are reported as problems too (`request_schema_invalid`, with the field and the constraint, never the value you sent): `max_failed_heads` of at least 1, a summary of at most 12000 characters, a tool-fallback package of at most 200 characters, and the field types. The submit responses are unchanged.
- **Field types:** a value of the wrong type for any field, such as a list or object given as `phase`, `execution_target` or `summary`, is a problem on that field (never a server error), and the other fields are still checked.
- **Independent fields:** each field is judged on its own, so one bad field does not hide another field's problem, including the path and command limits and the companion bound.
- **Action rule:** an implementation needs `push_pr_head` and `request_verification`, as the submit routes have always required; `edit_production` is not required, so a tests-only implementation stays a tests-only grant.
- **Limits:** paths, commands and failed heads per revision, from the repository scope (`continuation_path_limit_exceeded`, `continuation_command_limit_exceeded`, `continuation_failed_head_limit_exceeded`); an empty summary or the reserved companion trailer in a summary.
- **Initial plan:** `plan_metadata.allowed_paths` must be a non-empty list of closed file paths (`plan_allowed_paths_missing`); later amendments read it. Reserved keys are refused.
- **Stale authority:** unread stop, hold or decision Mail for the owner (`unread_authority_mail`, which names only the message id).
- **Amendment and continuation estimates:** an optional `estimate_active_minutes` (a number, or an object with `high` and optionally `low`) is compared with the repository scope's `max_item_effort_minutes` (default 120). An upper bound above it is `estimate_exceeds_window`, and one within 10 minutes produces `estimate_near_window`. An unusable value returns `estimate_invalid`. Preflight never stores the estimate. The one-hour proposal expiry (`github_continuation_proposal_expiry_seconds`) bounds the path from proposal to activation.

Initial plan submission and preflight check the upper end of `plan_metadata.estimate_active_minutes`. Estimates above the item effort ceiling return `effort_estimate_exceeds_ceiling`. An estimate within the ceiling but above `max_plan_estimate_minutes` returns `plan_estimate_exceeds_limit` with a message suggesting a split. An estimate equal to the plan limit is allowed. An accepted estimate sets the item's effort limit. The submit route checks new requests and preserves exact replays of recorded requests.

The audited repository setting `initial_paths_required` defaults to false. Enable it in the repository limits dialog or with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}`. When enabled, a new first-plan approval without a verified file list is refused with `plan_allowed_paths_missing` when the list is absent, or a path or linkage error when the list cannot be verified. Changes appear in the repository settings history.

For an acknowledged first plan with a file list, `pr_opened` and `pr_ready` compare the reported PR head with its merge base. The readiness note names files outside the plan as `initial_paths_out_of_scope` and reports incomplete evidence as `initial_paths_inconclusive`. The note appears alongside CI status, is refreshed for a newly observed head, and clears when an approved amendment takes effect. The final merge gate and any active revision's boundary still govern delivery.

The continuation and amendment submit routes run the same checks and refuse with the same first code and status as before, so a request that passes preflight is not refused for these rules. Rules that need stored state, such as budgets, a pending request or the repository head, are still checked only when you submit.

## Effort limits and extensions

When the Leader approves an initial plan without an estimate, the item's base effort limit takes the ceiling of the repository scope in effect at that decision. The recorded estimate stays empty. Work and its item detail show the base limit as “scope ceiling (no estimate).” Items already approved without a limit retain that state and continue to return `effort_limit_not_set` on extension requests.

The effort monitor sends its usual advisory notice at the limit. A defaulted limit uses all room under an unchanged repository scope ceiling. A ceiling increase can create room for an extension under the usual Leader rules.

When the bound Codex owner reports a usage-limit error, the effort monitor suspends its clock. It records a provider-blocked interval in the attempt's retrospective process time. The interval remains open if a later observation is unavailable. New native turn evidence from the bound owner closes the interval and starts a fresh effort span.

Codex activity is reported as `unknown` with reason `provider_usage_limit` during the block. Automatic wake follow-ups require known idle evidence. Usual wake follow-up rules apply when a later turn completes successfully and supplies that evidence.

Lease-bound owner progress and native contact renewal end all pending observation waits for the item with a `contact_renewed` outcome. An expired wait ends with an `expired` outcome after a new nudge supersedes it or the item leaves the dispatched state. The monitor can still promote a current expired wait once it confirms the observation gap. Only the current unexpired wait and an active operator pause can block a Leader extension on observation grounds. Resuming an active pause requires an admin.

- `POST /api/v1/agent-mail/effort-extensions` takes a Mail session of the item's current Leader. The body has `work_item_id`, `dispatch_nonce`, `minutes` (a whole number, at most the step cap), `expected_extension_minutes` (the extension total the Leader saw), `reason` and `evidence`. The MCP tool is `synth_city_extend_effort_limit`.
- A refusal's `detail` is one code: `effort_extension_stale`, `not_item_leader`, `extension_reason_required`, `extension_evidence_required`, `expected_extension_minutes_required`, `effort_limit_not_set`, `extension_exceeds_cap`, `effort_extension_total_changed`, `extension_exceeds_ceiling`, `effort_extension_not_acknowledged`, `effort_extension_paused` or `effort_extension_no_recent_activity`. A continuation that is active and that the owner acknowledged counts as acknowledged, until someone requests a scope amendment after it.
- At approval an estimate over the ceiling is refused with `effort_estimate_exceeds_ceiling`, and an unreadable estimate with `effort_estimate_invalid`.
- The repository scope setting is `max_item_effort_minutes`, changed with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}` (Team Director). It accepts 15 to 1440 and defaults to 120.

Repository scope settings control the Leader's extension step. The smaller of `effort_extension_cap_minutes`
and `effort_extension_cap_percent` of the original limit applies, rounded down to whole minutes. Either bound
can be set to zero to disable extensions. The scope ceiling still limits the total. Use
`PATCH /api/v1/agent-teams/github-scopes/{scope_id}` to change a scope setting with Team Director authority
and `GET /api/v1/agent-teams/github-scopes/{scope_id}/settings` to read its limits and audit history.

## Healthy work item scope amendments and submitted review settlement

The work-item scope amendment, revision review, submitted-revision settlement, Leader-run standard recovery (`leader-recovery/*`), reviewer binding, exact-head review, and remaining-work context endpoints all live under the `/api/v1/agent-teams/github-work-items/{item_id}/*` prefix and authenticate with the caller's Agent Mail session token (`X-Synth-City-Session-Token`).

See [Agent Teams API — Work item scope amendments, reviews, and leader recovery](/api/agent-teams#healthy-work-item-scope-amendments-and-submitted-review-settlement) for the full route list and rules.

### Continuation phases

A continuation or amendment request names one phase (used by `synth_city_decide_continuation` and recovery proposals):

> Temporary diagnostic changes (instrumentation, hosted log collection, probe edits) use phase `diagnostic` and must be reverted with `revert_diagnostic_changes`. Any change that stays in the PR, including re-adding tests or code, uses phase `implementation` and includes `push_pr_head` plus `request_verification`.

- **Example, `diagnostic`:** add a temporary log line to a probe script and read the hosted run's output. The PR returns to its approved baseline with `revert_diagnostic_changes` before the attempt can continue.
- **Example, `implementation`:** re-add a test that an earlier revision removed. The test is a permanent change, so the revision allows `push_pr_head` and `request_verification`, and the test stays in the PR.

### Campaign feature design verdicts

An independent verifier uses `synth_city_list_campaign_design_reviews` to find features whose tracked work has
merged. The list includes the design reference, the integration branch, preview and seed instructions, and
viewport widths. The verifier runs that repository's preview separately. If the repository provides no recipe,
use its own instructions and describe the run in the verdict.

`synth_city_record_campaign_design_verdict` records `matches`, `differs`, or `missing` for the exact integration
commit it reviewed. Attach a stable HTTPS screenshot link for each viewport or an output link for a nonvisual
review. List each difference with its element, severity and a short description. Share only evidence and
descriptions that the campaign can safely publish.

The repository poll creates a linked issue in the same campaign for each unresolved finding. A lost GitHub
response leaves the finding uncertain until the poll can read the original issue. The Director can accept a
specific finding with a reason through `POST /api/v1/agent-teams/campaign-design-findings/{finding_id}/accept`.
An acceptance preserves any existing follow-up link. See [Campaigns API — Campaign Design Reviews](/api/campaigns#campaign-design-reviews) for all design review endpoints and schemas.

### Set issue difficulty during triage

Send `{"difficulty":"low"}` with any one of `low`, `medium`, or `high` (`extra="forbid"`) to the route
for your authenticated role:

| Role | Endpoint |
| --- | --- |
| Current Leader, using the active Mail session | `PUT /api/v1/agent-mail/work-items/{work_item_id}/difficulty` |
| Team Director, through a direct access path | `PUT /api/v1/agent-teams/github-work-items/{work_item_id}/difficulty` |
| Team's bound Supervisor, using an external actor bearer token | `PUT /api/v1/external/agent-mail/work-items/{work_item_id}/difficulty` |

The Leader can use `synth_city_set_issue_difficulty(work_item_id, difficulty)`.
A successful write returns `difficulty`, `source`, and `actor_reference`.
The server derives attribution from the authenticated role. The Leader receives
`difficulty_override_protected` when the current choice is protected. Paused or
held work and items past triage refuse difficulty writes. GitHub App mode uses a
repository-scoped token with Issues write permission. A response of
`difficulty_write_uncertain` means GitHub may have changed the labels and the
Factory could not confirm the result. Read the issue and its recorded provenance
before attempting another write.
