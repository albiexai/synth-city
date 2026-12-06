# Plans

Browse and search local execution plans written by **Claude Code** or `update_plan` snapshots recorded by **Codex CLI**.

## Routes and Availability

- **Claude Code (read-only):** `/harnesses/claude-code/plans` (detail `/harnesses/claude-code/plans/:filename`) under **Harnesses → Claude Code → History & usage → Plans**.
- **Codex CLI (read-only):** `/harnesses/codex-cli/plans` (detail `/harnesses/codex-cli/plans/:filename`) under **Harnesses → Codex CLI → History & usage → Plans**.
- Both Claude Code and Codex CLI Plans pages are read-only and display a **View only** indicator. Legacy `/plans` and `/plans/:filename` routes redirect to the active harness path. Other harnesses do not have a Plans page.

## Claude Code Plans

Albiex Synth City reads Markdown plan files from `~/.claude/plans/` by default, or from the resolved `plansDirectory` setting when configured in Claude Code settings (relative `plansDirectory` values resolve against the selected project folder).

- **Summary cards:** **Total Plans**, **Date Range** (oldest to newest), and **Total Size** (combined plan files).
- **Date-grouped list & search:** Groups plans under **Today**, **This Week**, **This Month**, and **Older**, with instant client-side filtering by title, excerpt, or slug. Titles are extracted from the first `# Plan: ...` or `# ...` heading.
- **Plan detail view:** Shows rendered Markdown, metadata badges (modified date, file size, code block count, table count, filename), a **Contents** heading list, and **Linked Sessions** matched by plan slug.

## Codex CLI Plan Snapshots

For `codex-cli`, Synth City extracts structured `update_plan` tool payloads from local Codex session history (`CODEX_HOME` or `~/.codex` for the controller user, and `<scoped_home>/.codex` when scoped to another user) without exposing prompt text or raw tool outputs.

- **Summary cards:** **Plan Snapshots** (latest snapshot per Codex thread), **Date Range**, and **Source Size** (source JSONL data).
- **Search & detail view:** Client-side UI filtering matches the snapshot's title (repository basename and current `in_progress` step, or `"Codex plan snapshot"`), excerpt (current `in_progress` step or step-count summary), and thread slug; full-content search across all steps is available via `GET /api/v1/plans/search`. Opening a snapshot renders the latest plan steps with step and update counts plus a **Source Session** card showing the Codex thread ID, project path, and git branch.

## Scope and Permissions

- **Read-only:** Plans pages do not modify or delete plan files or Codex session history.
- **Project selector (list page):** Both Claude Code and Codex CLI Plans list pages render the **Project** selector (`?project=<path>`) to resolve project-level `plansDirectory` (Claude Code) or filter snapshots by project path (Codex CLI). The detail view (`/harnesses/:providerId/plans/:filename`) omits the selector and scope notice.
- **Global user scope:** Plans pages do **not** display the **Global scope of** user selector bar; instead, the list page displays a scope notice naming the default home directory (or generically referring to the "configured plans folder" when a custom `plansDirectory` is set, or "this data folder" when read access is denied). On the API side, `/api/v1/plans*` honors `X-Harness-Scope-User` and defaults to `HARNESS_AGENT_USER` when configured.

## Related Documentation

- [Plans API](/api/plans)
- [Harnesses](/features/harnesses)
- [Folders](/features/folders)
