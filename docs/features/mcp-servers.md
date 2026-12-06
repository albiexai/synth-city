# MCP Servers

Manage Model Context Protocol (MCP) servers under **Harnesses → Claude Code → MCP servers** (`/harnesses/claude-code/mcp`) and **Harnesses → Codex CLI → MCP servers** (`/harnesses/codex-cli/mcp`). The other six registered harnesses do not have native MCP UI pages.

## Overview

For **Claude Code**, the MCP Servers page has two tabs:

- **My Servers** — view, add, edit, test, toggle, and remove configured MCP servers
- **Registry** — browse and install servers from the [MCP Registry](https://registry.modelcontextprotocol.io)

For **Codex CLI**, the page switches to **Codex MCP Servers** (see [Codex CLI](#codex-cli) below).

## How to Use (Claude Code)

### Viewing Servers

The **My Servers** tab shows configured servers as cards displaying:

- Server name and connection status (connected, failed, needs-auth, not-tested)
- Transport type (`stdio` command or `http`/`sse` URL)
- Scope badge (`user`, `project`, `plugin`, or red `enforced` badge for managed servers)
- Tool, resource, and prompt counts (from cached test results)
- Enable/disable toggle

### Adding a Server

Click **Add Server** to open the 5-step wizard:

1. **Choose Server Type** — select **Standard I/O (stdio)**, **Server-Sent Events (SSE)**, or **HTTP**
2. **Configure Server** — enter the server name and connection details (command and arguments for `stdio`, or URL for `http`/`sse`)
3. **Environment Variables** — optionally add key/value environment variables
4. **Choose Scope** — select `user` or `project`
5. **Review & Save** — review the configuration and save

To add or edit custom **HTTP Headers** on an `http` or `sse` server, edit the server after creation (or pass `headers` via the [MCP Servers API](/api/mcp)).

### Testing Servers

Click the **test button** on a server card or **Test All** to verify connectivity. Testing:

- Verifies the command or URL is reachable
- For `stdio` and `http` servers, communicates via the MCP JSON-RPC protocol, discovers available tools, resources, and prompts (up to 200 items cached per category), and caches results for display on the card and detail view
- For `sse` servers, performs an HTTP `GET` reachability check only (no MCP JSON-RPC discovery or cached tool/resource/prompt listing)

::: info
Timeouts depend on transport: `stdio` uses 30 seconds (`npx`-based servers may need extra startup time on first run); `http` uses 10 seconds for `initialize` and `tools/list` and 5 seconds for `resources/list` and `prompts/list`; `sse` uses 5 seconds.
:::

### Server Detail View

Click a server card to open full details:

- Configuration details (command and arguments or URL, environment variables with sensitive keys masked, and HTTP header count)
- Cached connection test results, server version, and capabilities
- Lists of discovered tools, resources, and prompts (up to 200 items each, for `stdio` and `http` servers)
- **Authentication** section for `http`/`sse` servers (**Authenticate** / **Re-authenticate** via OAuth popup)
- Per-server **Approval Override**

### Server Approval Settings

Expand the **Server Approval Settings** panel to configure how Claude Code handles MCP tool approvals:

| Mode | Behavior |
|------|----------|
| **Ask every time** (`ask-every-time`) | Prompt before each tool use (default) |
| **Always allow** (`always-allow`) | Auto-approve tool calls |
| **Always deny** (`always-deny`) | Block tool calls |

Per-server overrides let you set different policies for individual servers.

### Browsing the Registry

Switch to the **Registry** tab to discover pre-built MCP servers. Search by name, inspect the latest version, and install servers directly into user or project configuration.

## Codex CLI

At `/harnesses/codex-cli/mcp`, **Codex MCP Servers** manages MCP entries through the `codex mcp` CLI command surface:

- Lists configured Codex MCP servers
- Adds new MCP servers in either **Command** (`stdio`) or **URL** mode
- Removes configured MCP servers

Claude Code's **Server Approval Settings** and **Registry** tab are not part of the Codex CLI MCP surface.

## Configuration and Access

Claude Code MCP servers are stored in:

| File | Scope | Description |
|------|-------|-------------|
| `~/.claude.json` | User | Global MCP servers |
| `<project>/.mcp.json` | Project | Project-specific servers |
| `/etc/claude-code/managed-mcp.json` (Linux) | Managed | Enterprise-enforced read-only servers (macOS/Windows use the platform `ClaudeCode` directory) |

Plugin-provided and managed servers are read-only and shown with distinct badges.

- **Director key:** Because MCP server changes and connectivity tests (`POST .../test`, `POST .../test-all`) execute configured commands or network requests, all MCP write/test actions require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** Claude Code MCP follows the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs. Codex MCP operates on the controller user's `$CODEX_HOME`.

## Tips

- Use **project-scoped** servers for tools specific to a codebase (for example, database access).
- Use **user-scoped** servers for tools you want across repositories.
- **Test servers** after adding them to verify connectivity and cache discovered tools.
- **Managed servers** appear under an amber **Enterprise** section header with red **`enforced`** badges on each card and cannot be modified.
- Sensitive environment variable values (keys containing `key`, `token`, `secret`, `password`, or `credential`) are masked in API responses and the UI; non-sensitive environment variable values are shown in plaintext.
