# MCP Servers API

Manage Claude Code MCP server connections, test connectivity, configure approvals, and browse the MCP registry. *(For Codex CLI MCP endpoints, see [Providers API](/api/providers#codex-inventory).)*

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write and action methods (`POST`, `PUT`, `DELETE` — including `/test`, `/test-all`, `/toggle`, `/auth/start`, `/approval-settings`, and `/registry/install`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** User-scope MCP config reads and writes follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Server Management

### List Servers

```http
GET /api/v1/mcp/servers?project_path={path}
```

Returns all configured MCP servers across user, project, plugin, and managed scopes (sensitive env var values are masked).

**Response:**

```json
{
  "servers": [
    {
      "name": "postgres",
      "type": "stdio",
      "scope": "user",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-postgres"],
      "disabled": false,
      "tools": [],
      "resources": [],
      "prompts": []
    }
  ]
}
```

### Get Server

```http
GET /api/v1/mcp/servers/{name}?scope={scope}&project_path={path}
```

### Add Server

```http
POST /api/v1/mcp/servers?project_path={path}
```

**Request Body:**

```json
{
  "name": "my-server",
  "type": "stdio",
  "scope": "user",
  "command": "node",
  "args": ["server.js"],
  "env": { "API_KEY": "..." }
}
```

Types: `stdio`, `http`, `sse`.

### Update Server

```http
PUT /api/v1/mcp/servers/{name}?scope={scope}&project_path={path}
```

### Delete Server

```http
DELETE /api/v1/mcp/servers/{name}?scope={scope}&project_path={path}
```

`scope`: `user`, `project`, or `local`.

### Toggle Server

```http
POST /api/v1/mcp/servers/{name}/toggle
```

```json
{ "disabled": true }
```

## Testing

### Test Server

```http
POST /api/v1/mcp/servers/{name}/test?scope={scope}&project_path={path}
```

Tests connectivity and, for `stdio` and `http` servers, discovers and caches up to 200 tools, resources, and prompts per category. Timeouts: `stdio` 30s; `http` 10s (`initialize`, `tools/list`) and 5s (`resources/list`, `prompts/list`); `sse` 5s HTTP `GET` reachability check only (no JSON-RPC discovery or caching).

### Test All Servers

```http
POST /api/v1/mcp/servers/test-all?project_path={path}
```

Tests all servers and returns results for each.

## OAuth

### Check Auth Status

```http
GET /api/v1/mcp/servers/{name}/auth-status?scope={scope}
```

### Start OAuth Flow

```http
POST /api/v1/mcp/servers/{name}/auth/start?scope={scope}
```

Returns `{ "auth_url": "...", "state": "..." }`.

### OAuth Callback

```http
GET /api/v1/mcp/auth/callback?code={code}&state={state}
```

Returns an HTML page (`text/html`) that posts the OAuth result back to the browser window.

## Approval Settings

### Get Settings

```http
GET /api/v1/mcp/approval-settings
```

### Update Settings

```http
PUT /api/v1/mcp/approval-settings
```

```json
{
  "default_mode": "ask-every-time",
  "server_overrides": [
    { "server_name": "postgres", "mode": "always-allow" }
  ]
}
```

`default_mode` and each override's `mode` accept `ask-every-time`, `always-allow`, or `always-deny`. `server_overrides` must be a JSON array of `{server_name, mode}` objects (sending an object/map returns `422`).

## Registry

### Search

```http
GET /api/v1/mcp/registry/search?q={query}&limit={limit}&cursor={cursor}
```

### List Server Versions

```http
GET /api/v1/mcp/registry/servers/{server_name}/versions
```

Returns all available versions for a registry server (`502` on upstream registry errors).

### Get Server Details

```http
GET /api/v1/mcp/registry/servers/{server_name}/versions/{version}
```

### Install from Registry

```http
POST /api/v1/mcp/registry/install?project_path={path}
```

```json
{
  "server_name": "postgres",
  "scope": "user",
  "package_registry_type": "npm",
  "package_identifier": "@modelcontextprotocol/server-postgres"
}
```
