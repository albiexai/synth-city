# CC Bridge API

::: warning Legacy route
Use `/api/v1/agent-bridge/*` for new provider-aware clients. `/api/v1/cc-bridge/*` remains for compatibility with Claude Code-only integrations.
:::

Monitor and manage live Claude Code terminal sessions in Albiex Synth City.

## Authentication

Admin authority means a signed-in admin or the emergency key (`X-Synth-City-Operator-Token`). See the [v4.5 API authority inventory](/api/v4.5-authority#cc-bridge).

- **Reads:** Listing sessions needs a signed-in user. The preview and a read-only token need a discovered session and either Admin authority or a member who directs the team of the pane's current slot (`403 admin_required` otherwise).
- **Admin:** `GET /token?purpose=interactive`, `POST /sessions`, and `DELETE /sessions/{target}` require Admin authority. Agent session tokens are never accepted.
- **WebSocket:** Requires a single-use 30-second token sent in `Sec-WebSocket-Protocol: deck-terminal.{token}` and passes same-origin validation when `Origin` is present.

## REST Endpoints

### List Sessions

```http
GET /api/v1/cc-bridge/sessions
```

Returns discovered Claude Code tmux sessions.

### Get Preview

```http
GET /api/v1/cc-bridge/sessions/{target}/preview
```

Returns a text snapshot of the terminal pane. A signed-in admin or the emergency key can preview any discovered session. A member can preview only a session bound to a current slot of a team they direct (`403 admin_required` otherwise). An undiscovered target returns `404 session_not_found`.

### Generate WebSocket Token

```http
GET /api/v1/cc-bridge/token?target={target}&purpose=readonly
```

Returns a 30-second, single-use token for one exact tmux target and purpose. `purpose=interactive` requires Admin authority; agent session tokens do not grant interactive access. Read-only tokens cannot be upgraded by a WebSocket query or mode frame. The modern Agent Bridge uses the same policy.

### Spawn Session

```http
POST /api/v1/cc-bridge/sessions
X-Synth-City-User-Session: {user_session}
```

```json
{
  "directory": "/path/to/project",
  "mode": "plain",
  "worktree_name": "feature-x",
  "skip_permissions": false
}
```

Modes: `plain`, `worktree`, `resume`.

The legacy Claude Code endpoint uses the same spawn and kill service as Agent Bridge. Resume with an empty `directory` requires a matching Claude transcript; otherwise, provide the directory explicitly. Spawning and killing require Admin authority.

### Kill Session

```http
DELETE /api/v1/cc-bridge/sessions/{target}?cleanup_worktree={bool}
X-Synth-City-User-Session: {user_session}
```

## WebSocket

### Attach to Terminal

```http
WS /api/v1/cc-bridge/sessions/{target}/terminal?mode={mode}
```

Send the token as the single WebSocket subprotocol `deck-terminal.{token}`, not in the URL. Modes: `readonly` or `interactive`, matching the token's purpose and target exactly. Do not log WebSocket subprotocol headers.

Provides full PTY relay — terminal output streams to the client, and in interactive mode, keystrokes are sent to the session.
