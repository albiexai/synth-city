# Agent Bridge API

Provider-aware live terminal monitoring for Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI, Pi, Muse Code, Antigravity CLI, and isolated `oh-my-pi` tmux sessions in Albiex Synth City.

## Authentication

With sign-in off, the Director key (`X-Synth-City-Operator-Token`) satisfies Admin authority. Listing sessions, the preview, and issuing a read-only or attachment ticket need no credential. An interactive ticket needs Admin authority, and the attachment routes, including the attachment list, need a fresh attachment ticket, as the table shows. With sign-in on, see the [v4.5 API authority inventory](/api/v4.5-authority#agent-bridge).

| Route | Access with sign-in off | Access with sign-in on |
| --- | --- | --- |
| `GET /sessions` | None | User |
| `GET /sessions/{target}/preview` | None; the target must be a discovered session (`404 session_not_found` otherwise) | Admin or the emergency key for any discovered session; a member only for a session bound to a current slot of a team they direct (`403 admin_required` otherwise) |
| `GET /token?purpose=readonly` | None | Same rule as the preview |
| `GET /token?purpose=attachment` | None | User or eligible agent |
| `GET /token?purpose=interactive` | Admin: the Director key; agent session tokens are never accepted | Admin: a signed-in admin or the emergency key |
| `WS /sessions/{target}/terminal` | Single-use 30-second token via `Sec-WebSocket-Protocol: deck-terminal.{token}` (plus same-origin check when `Origin` is present) | Same, and a member's team binding and Director assignment are checked again at attach |
| `POST`/`GET /sessions/{target}/attachments`, `DELETE /sessions/{target}/attachments/{attachment_id}` | Fresh `purpose=attachment` token in `X-Synth-City-Terminal-Token` (plus same-origin check when `Origin` is present) | Same |
| `POST /sessions/{target}/attachments/{attachment_id}/paste` | Fresh `purpose=attachment` token **and** either Admin (the Director key) or a current MCP Mail session bound to that exact live pane | Fresh `purpose=attachment` token **and** either Admin (a signed-in admin or the emergency key) or a current MCP Mail session bound to that exact live pane |
| `POST /sessions` | Admin (the Director key), or a qualifying connected MCP Mail session (`mail_capability_tokens_required=true`) for a `plain` session using its own provider and repository with no launch overrides (`403 operator_spawn_override_required` otherwise) | Admin (a signed-in admin or the emergency key), or the same restricted MCP Mail session path |
| `DELETE /sessions/{target}` | Admin: the Director key | Admin: a signed-in admin or the emergency key |

## Endpoints

### List Sessions

```http
GET /api/v1/agent-bridge/sessions?provider={provider_id}
```

`provider` is optional. Supported values are `claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli`, `antigravity-cli`, and `omp-cli` *(isolated loopback-stub test instance only)*.

```json
{
  "sessions": [
    {
      "provider": "codex-cli",
      "provider_display_name": "Codex",
      "tmux_target": "repo-1234:0.0",
      "session_name": "repo-1234",
      "window_name": "main",
      "pane_id": "%1",
      "cwd": "/home/user/repo",
      "pid": "12345",
      "status": "active",
      "team_preset_id": 10,
      "team_preset_name": "Release validation",
      "team_slot_id": 20,
      "team_slot_name": "Reviewer",
      "team_slot_position": 2,
      "team_slot_role": "planner-reviewer",
      "team_slot_charter": "Review the plan and implementation against release goals.",
      "team_slot_color": "purple",
      "mail_member_id": 42,
      "mail_member_name": "Reviewer",
      "mail_repo_id": "repo-123",
      "mail_mcp_session_id": 81,
      "mail_wake_enabled": true,
      "mail_wake_state": "wakeable",
      "mail_wake_reason": null,
      "mail_wake_target": "repo-1234:0.0"
    }
  ],
  "count": 1
}
```

Team fields are present only for sessions launched from Agent Teams. Manual tmux sessions fall back to provider, repo, and tmux metadata with no team slot color.

The `mail_*` values are a redacted, per-pane projection. A member is included only when the discovered pane matches an observed Agent Mail session. `mail_mcp_session_id` is set only for one fresh authenticated MCP session bound to that pane's PID and process start, provider, and member. Wake states are `wakeable`, `opted_out`, `stale`, `ambiguous`, or `unbound`; `mail_wake_reason` gives the corresponding reason code when the pane cannot be woken. `mail_wake_target` is present only when the Agent Mail service confirms that exact pane is currently wakeable. Session listing is read-only: it does not synchronize or update observed sessions. These fields never expose capability tokens or their hashes.

### Get Preview

```http
GET /api/v1/agent-bridge/sessions/{target}/preview
```

Returns a captured pane preview. With sign-in on, an admin or the operator key can preview any discovered session. A member can preview only a session bound to a current slot of a team they direct (`403 admin_required` otherwise). An undiscovered target returns `404 session_not_found`.

### Get Terminal Token

```http
GET /api/v1/agent-bridge/token?target={target}&purpose=readonly
```

Returns a 30-second, single-use token bound to one exact tmux target and purpose. `purpose=readonly` is available for terminal viewing, and `purpose=attachment` is used for attachment routes. `purpose=interactive` requires Admin authority: the Director key with sign-in off, or a signed-in admin or the emergency key with sign-in on. With sign-in on, `purpose=readonly` follows the preview rule and `purpose=attachment` needs a signed-in user or an eligible agent. A ticket can be used only for its issued purpose and target.

### Attach Terminal

```http
WS /api/v1/agent-bridge/sessions/{target}/terminal?mode={mode}
```

Send the issued token as the single WebSocket subprotocol `deck-terminal.{token}`, not in the URL. `mode` must match the token's purpose (`readonly` or `interactive`) and the target must match exactly. The browser requests a new, operator-authorized token when switching to interactive mode. Origin validation is an additional browser check, not a substitute for the token; clients without an Origin header still need a valid scoped grant. Do not log WebSocket subprotocol headers.

### Image Attachments

Use image attachments to upload a screenshot or mockup to the Albiex Synth City host, then paste a file-path prompt into a live tmux session.

All attachment endpoints require a fresh token from `GET /api/v1/agent-bridge/token?target={target}&purpose=attachment` in the `X-Synth-City-Terminal-Token` header. Pasting into a terminal also requires Admin authority, including for a session on the caller's own team. A current MCP Mail session can instead paste into its own live bound pane (see below).

```http
POST /api/v1/agent-bridge/sessions/{target}/attachments
Content-Type: multipart/form-data
X-Synth-City-Terminal-Token: {token}
```

Multipart fields:

- `file`: PNG, JPEG, WebP, or GIF image
- `template`: optional built-in prompt template name
- `prompt`: optional prompt template containing `{path}`
- `created_by`: optional source label (default `"deck-ui"`)

```json
{
  "id": 123,
  "target": "repo-1234:0.0",
  "provider": "codex-cli",
  "mime_type": "image/png",
  "size_bytes": 482103,
  "agent_path": "/home/user/.albiex-synth-city/bridge-attachments/repo-1234/2026-06-29/185422-a1b2c3d4.png",
  "prompt_text": "Please inspect this image: /home/user/.albiex-synth-city/bridge-attachments/repo-1234/2026-06-29/185422-a1b2c3d4.png"
}
```

```http
POST /api/v1/agent-bridge/sessions/{target}/attachments/{attachment_id}/paste
X-Synth-City-Terminal-Token: {token}
```

```json
{
  "submit": false,
  "require_interactive_relay": true
}
```

`submit: true` sends Enter after a short delay. Generated prompt text strips newlines so `submit: false` cannot submit accidentally.

In either sign-in mode, an admin can paste to any target. A current MCP Agent Mail session can paste only into its own live bound pane. The origin and the target-bound attachment ticket are checked first: a mismatched origin returns `403 Invalid origin`, and a missing, expired or mismatched ticket returns `401 Invalid or expired token`. After the ticket is accepted, a session whose ownership check fails for the target returns `403 attachment_target_not_owned`.

When `require_interactive_relay` is `true`, the backend rejects the paste with `409` unless an active websocket relay for that target exists and is currently interactive. The web UI sets this flag so read-only mode is enforced server-side for UI paste actions.

```http
GET /api/v1/agent-bridge/sessions/{target}/attachments
DELETE /api/v1/agent-bridge/sessions/{target}/attachments/{attachment_id}
```

Attachments are stored by default under `~/.albiex-synth-city/bridge-attachments`. In remote deployments, this path is on the Synth City host and must be readable by the tmux agent process.

Configuration:

- `BRIDGE_ATTACHMENT_DIR`: host storage directory
- `BRIDGE_ATTACHMENT_AGENT_ROOT`: optional agent-visible root to use in pasted paths
- `BRIDGE_ATTACHMENT_MAX_BYTES`: maximum accepted upload size
- `BRIDGE_ATTACHMENT_RETENTION_DAYS`: retention window for startup cleanup
- `BRIDGE_ATTACHMENT_MAX_PER_SESSION_PER_DAY`: per-session daily upload limit

Agentic interfaces can use the MCP shim tools:

- `synth_city_attach_image_to_bridge_session(target, file_path, submit, prompt)`
- `synth_city_list_bridge_attachments(target)`
- `synth_city_paste_bridge_attachment(target, attachment_id, submit)`

The paste tools call the same REST endpoint and follow the paste rules above: the origin and ticket checks come first, and a session that does not own the live target pane receives `403 attachment_target_not_owned`. If paste is refused after upload, the attach tool returns the stored attachment and the error. `file_path` is resolved on the MCP host. The backend validates the image and copies it into the attachment store before generating the agent-visible prompt.

### Spawn Session

```http
POST /api/v1/agent-bridge/sessions
X-Synth-City-Operator-Token: {operator_token}
```

Requires Admin authority (the Director key with sign-in off; a signed-in admin or the emergency key with sign-in on). The route names no team, so a team Director assignment does not satisfy it. A qualifying connected MCP Agent Mail session (`X-Synth-City-Session-Token` when `mail_capability_tokens_required=true`) can also launch a `plain` session for its own provider and repository without launch overrides (other providers, modes, repositories, or overrides return `403 operator_spawn_override_required`).

Claude Code example:

```json
{
  "provider": "claude-code",
  "directory": "/home/user/repo",
  "mode": "plain",
  "prompt": "Review the current branch"
}
```

Codex example:

```json
{
  "provider": "codex-cli",
  "directory": "/home/user/repo",
  "mode": "resume",
  "use_last": true,
  "model": "gpt-5.5",
  "approval_policy": "on-request"
}
```

Codex on Amazon Bedrock:

```json
{
  "provider": "codex-cli",
  "directory": "/home/user/repo",
  "mode": "plain",
  "platform": "bedrock",
  "aws_region": "us-east-2",
  "aws_profile": "bedrock-prod",
  "bedrock_model": "openai.gpt-5.5"
}
```

When `platform` is `bedrock` for Codex, Agent Bridge launches Codex with `model_provider = "amazon-bedrock"` as a per-session config override. `aws_region` and `aws_profile` are optional non-secret environment hints; AWS credentials must already be available to the spawned process through the environment or AWS SDK credential chain.

Copilot example:

```json
{
  "provider": "copilot-cli",
  "directory": "/home/user/repo",
  "mode": "resume",
  "use_last": true,
  "model": "claude-sonnet-4.6",
  "agent": "planner",
  "context_tier": "long_context",
  "reasoning_effort": "high",
  "plan": true,
  "remote": true
}
```

OpenCode 2 example:

```json
{
  "provider": "opencode-cli",
  "directory": "/home/user/repo",
  "mode": "plain",
  "model": "anthropic/claude-sonnet-4.6",
  "agent": "plan",
  "skip_permissions": true
}
```

OpenCode launches with `--standalone`. A plain launch chooses an exact `ses_…` session id and returns it as `session_id`; resume needs that id (`"mode": "resume", "session_id": "ses_…"`). `use_last` is refused with the block code `opencode_continue_unsupported`. `model` must be `provider/model`, optionally with `#variant`, and reaches the member through `OPENCODE_CONFIG_CONTENT` together with `agent`. `skip_permissions` maps to `--auto`.

### Delete Session

```http
DELETE /api/v1/agent-bridge/sessions/{target}?cleanup_worktree={bool}
X-Synth-City-Operator-Token: {operator_token}
```

Requires admin authority (the Director key, or a signed-in admin when sign-in is on). Kills the tmux session or pane target (pass `cleanup_worktree=true` to also remove an associated worktree).

## Legacy Route

`/api/v1/cc-bridge/*` remains for compatibility. New clients should use `/api/v1/agent-bridge/*`.
