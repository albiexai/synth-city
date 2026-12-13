# Context Window

Inspect live context window fill, prompt cache efficiency, turn-by-turn token growth, and top file/tool consumers across recent **Claude Code** sessions.

## Route and Availability

- **Claude Code:** `/harnesses/claude-code/context` under **Harnesses → Claude Code → History & usage → Context window** (legacy `/context` redirects to `/harnesses/<active-harness>/context`, which resolves here when Claude Code is the active/default harness).
- **Claude Code only:** Codex CLI and the other registered harnesses do not have a native Context window adapter (Codex exposes diagnostics-only metadata via `GET /api/v1/providers/codex-cli/usage-context-diagnostics`).

## Active Sessions List

Context Window scans Claude Code JSONL transcripts under `~/.claude/projects/` and lists sessions modified within the **last hour**, sorted with active sessions first and then by context fill percentage descending.

- Sessions modified within the **last 10 minutes** display a green **Active** badge.
- Each card shows the project display name, model badge, 8-character session ID prefix, and a color-coded context fill progress bar.
- The list **auto-polls every 10 seconds** while the browser tab is visible, pauses when the tab is hidden, and refreshes immediately when you return to the tab. Click **Refresh** to reload both the session list and the selected session's analysis on demand.

## Session Analysis

Selecting a session card loads its full breakdown. Toggle the **Help** button in the page header to show inline explanations on every card and table.

### Top Summary Row

- **Context Gauge:** Semicircular fill gauge showing current context tokens (`cache_read_input_tokens + cache_creation_input_tokens + input_tokens` from the latest assistant turn) against the model's context limit (`200k` by default; `1M` for `claude-sonnet-4-6`, `claude-opus-4-7`, and `claude-sonnet-5`).
- **Projections:** Displays **Turns Used**, **Avg/Turn**, **Turns Left** (prefixed with `~`), and a status badge based on fill percentage:

| Context fill | Zone color | Badge label |
| --- | --- | --- |
| `< 50%` | Green | **Plenty of room** |
| `50% – 79.9%` | Yellow | **Moderate usage** |
| `80% – 94.9%` | Orange | **Getting full** |
| `>= 95%` | Red | **Near limit** |

- **Cache Efficiency:** Shows **Hit Ratio** percentage alongside **Cache Read**, **Cache Write**, and **Uncached** token totals.

### Charts and Tables

- **Context Window Over Time:** Stacked area chart tracking `Cache Read`, `Cache Creation`, and `Input Tokens` across each turn against the model's maximum context window.
- **Context Composition:** Stacked bar and category table breaking down estimated token usage across `System prompt`, `System tools`, `MCP tools`, `Custom agents`, `Memory files`, `Skills`, `Messages`, `Autocompact buffer`, and `Free space` (the four itemized categories — `MCP tools`, `Custom agents`, `Memory files`, and `Skills` — are expandable).
- **Top File Reads:** Up to 20 files read during the session, showing shortened file path (with repeat badges such as `x3`), **Reads**, and **Est. Tokens**.
- **Tool Usage:** Up to 20 tools invoked during the session, showing **Calls**, **Total Tokens**, and **Avg / Call** to spot tools returning large results.

## Scope and Permissions

- **Read-only:** Context Window never writes to transcripts or terminates sessions.
- **No scope/project selector bar:** Context Window does not display the Project selector or the **Global scope of** selector bar. It displays a scope notice naming the scanned `projects` directory (or reporting if it is unreadable). The backend `/api/v1/context/*` routes run under `SCOPED` (`X-Harness-Scope-User`, defaulting to `HARNESS_AGENT_USER` when configured).

## Related Documentation

- [Context API](/api/context)
- [Sessions](/features/sessions)
- [Usage Tracking](/features/usage)
