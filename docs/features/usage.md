# Usage Tracking

Monitor Claude Code token usage, estimated costs, and 5-hour billing blocks with daily and monthly charts at **Harnesses → Claude Code → Usage** (`/harnesses/claude-code/usage`). This native page is Claude Code only (Codex CLI usage parity is not supported).

## Overview

The Usage Tracking page aggregates token usage data from Claude Code session transcripts and displays costs, trends, billing block analysis, and CSV/JSON export.

## How to Use

### Filtering, Export, and Summary Cards

- **Filter:** Use the project dropdown to view usage for a specific registered project or **All Projects**.
- **Export:** Download usage data as **CSV** or **JSON**; exports respect the active project filter (downloads navigate directly to `/api/v1/usage/export` without an `X-Harness-Scope-User` header, so they read the server's default harness scope user).
- **Summary Cards:** Rendered above all tabs, showing total tokens, total estimated cost, cache token breakdown (creation and read), and key metrics.

### Overview Tab

Displays daily cost, monthly usage, and recent 14-day daily usage charts.

### Daily Tab

Detailed daily usage and cost graphs plotting:

- **Input tokens** — prompt tokens sent to Claude
- **Output tokens** — response tokens from Claude
- **Cache read** — tokens read from cache

*(Cache creation totals are reported in the **Cache Tokens** summary card above the tabs.)*

### Sessions Tab

Lists the 20 most recent sessions (from up to 100 fetched) with columns for **Project** (including an 8-character session ID), **Tokens**, **Cost**, **Models**, and **Last Activity**.

### Monthly Tab

Month-over-month trend charts showing usage and cost patterns.

### Blocks Tab

View 5-hour billing windows:

- Current active block with time remaining (highlighted with a live indicator dot on the tab)
- Recent completed blocks with token totals and estimated costs

## Configuration and Scope

Usage data is read-only. Claude Code stores session usage records inside its project transcript JSONL files:

```text
~/.claude/projects/{project-folder}/*.jsonl
```

- **Caching:** Albiex Synth City uses two cache layers:
  - **Client-side (`localStorage`):** 2-minute TTL (keyed by scope user, data directory, and project). Clicking **Refresh** clears the client-side cache and re-fetches from the backend.
  - **Backend (SQLite):** 5-minute TTL (`CACHE_TTL_MINUTES = 5`). Clicking **Refresh** does not invalidate the backend cache; call `POST /api/v1/usage/cache/invalidate` (a [signed-in admin](/guide/users-and-team-directors#roles-and-the-first-admin) or the [emergency key](/guide/users-and-team-directors#the-emergency-operator-key)) to force an immediate backend re-parse.
- **Harness scope:** This page does not render the **Global scope of** UI selector bar. It reads the server's default harness scope user (`HARNESS_AGENT_USER` when set, otherwise the controller) and honors `X-Harness-Scope-User` via the API or `?scope_user=` in the URL. A scope banner always indicates which directory is being read (or shows an error alert if unreadable).

## Tips

- **Cache tokens** (creation + read) can significantly impact costs — monitor the summary card breakdown.
- **Billing blocks** show 5-hour windows — useful for understanding burst usage patterns.
- Costs are estimated using per-model, per-token-type pricing.
- Click **Refresh** to bypass the 2-minute browser cache, or call `POST /api/v1/usage/cache/invalidate` to bypass the 5-minute backend cache.
