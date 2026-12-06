# Usage Tracking

Monitor Claude Code token usage, estimated costs, and 5-hour billing blocks with daily and monthly charts at **Harnesses → Claude Code → Usage** (`/harnesses/claude-code/usage`). This native page is Claude Code only (Codex CLI usage parity is not supported).

## Overview

The Usage Tracking page aggregates token usage data from Claude Code session transcripts and displays costs, trends, billing block analysis, and CSV/JSON export.

## How to Use

### Filtering and Export

- **Filter:** Use the project dropdown to view usage for a specific registered project or **All Projects**.
- **Export:** Download usage data as **CSV** or **JSON**; exports respect the active project filter.

### Overview Tab

Summary cards show total tokens, total estimated cost, and key metrics, alongside daily cost, monthly usage, and recent 14-day daily usage charts.

### Daily Tab

Detailed daily usage and cost graphs broken down by token type:

- **Input tokens** — prompt tokens sent to Claude
- **Output tokens** — response tokens from Claude
- **Cache creation** — tokens written to cache
- **Cache read** — tokens read from cache

### Sessions Tab

A sortable table listing individual sessions (up to 100 per query) with date, model, input/output tokens, and estimated cost.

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

- **Client-side cache:** Albiex Synth City caches parsed usage chart data in `localStorage` with a **2-minute TTL** (keyed by scope user, data directory, and project) for fast repeat loads. Click **Refresh** to bypass the cache and reload immediately.
- **Global scope:** Usage reads follow the **Global scope of** selector (`X-Harness-Scope-User`, defaulting to `HARNESS_AGENT_USER` when set) and display a scope notice if the selected user's projects folder cannot be read.
- **Director key:** Invalidating the backend usage cache (`POST /api/v1/usage/cache/invalidate`) requires the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.

## Tips

- **Cache tokens** (creation + read) can significantly impact costs — monitor the breakdown.
- **Billing blocks** show 5-hour windows — useful for understanding burst usage patterns.
- Costs are estimated using per-model, per-token-type pricing.
- Click **Refresh** whenever you want the latest numbers without waiting for the 2-minute client cache to expire.
