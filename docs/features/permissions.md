# Permissions

Visual rule builder for controlling which operations Claude Code can perform, located at **Harnesses → Claude Code → Permissions** (`/harnesses/claude-code/permissions`). This native page is Claude Code only.

## Overview

The Permissions page lets you define allow, ask, and deny rules using pattern matching, plus default permission settings. Rules control tool access at both user and project scopes.

## How to Use

### Viewing Rules

Rules are organized in three tabs:

- **Allow** — operations Claude Code can perform automatically
- **Ask** — operations that prompt for confirmation before executing
- **Deny** — operations that are blocked entirely

Each rule shows its pattern (for example, `Bash(npm run *)`) and scope badge.

### Creating Rules

Click **Add Allow Rule**, **Add Ask Rule**, or **Add Deny Rule** on the matching tab to open the rule builder:

1. **Rule Type** — select Allow, Ask, or Deny
2. **Tool** — choose a tool (`Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `WebFetch`, `Task`, `Skill`, `MCP`, `TodoWrite`, `NotebookEdit`)
3. **Pattern (optional)** — enter an argument pattern with wildcards, or click a **Quick Patterns** preset
4. **Scope** — set `user` (global) or `project` (per-project)

### Pattern Syntax

Rules use `Tool(pattern)` format with glob wildcards:

| Pattern | Matches |
|---------|---------|
| `Bash` | All Bash commands |
| `Bash(npm run *)` | Any `npm run` command |
| `Read(*.env)` | Reading `.env` files |
| `Write(/tmp/*)` | Writing to `/tmp/` |
| `WebFetch(domain:*.anthropic.com)` | Fetching from Anthropic domains |
| `MCP(postgres:*)` | All tools from the `postgres` MCP server (`MCP(server:tool)` or `MCP(server:*)`) |
| `Task:explore` | Explore subagent task type (`Task(*)` for all subagent tasks) |
| `Skill(code-review)` | Specific skill |

### Evaluation Order

Rules are evaluated with deny taking highest priority:

1. **Deny** rules are checked first — if matched, the operation is blocked
2. **Ask** rules are checked next — if matched, the user is prompted
3. **Allow** rules are checked last — if matched, the operation proceeds
4. If no rules match, the **Default Permission Mode** applies

### Permission Settings

The **Permission Settings** card provides:

- **Default Permission Mode** — `PUT /api/v1/permissions/settings` accepts four modes:
  - `default` — ask for permission on unmatched operations
  - `acceptEdits` — auto-approve file edits, ask for other operations
  - `dontAsk` — auto-approve unmatched operations (use with caution)
  - `plan` — propose changes without executing
  *(The dropdown also displays Claude Code's `bypassPermissions` and `delegate` options, which the Permissions API rejects with HTTP 400; configure those in **Configuration → Settings Editor** if needed.)*
- **Disable Bypass Permissions Mode** — prevents using `--dangerously-skip-permissions`
- **Additional Allowed Directories** — paths outside the project that Claude Code can access

## Configuration and Access

| File | Scope |
|------|-------|
| `~/.claude/settings.json` → `permissions` | User rules and settings |
| `<project>/.claude/settings.json` → `permissions` | Project rules and settings |

Rules are stored as arrays under `allow`, `ask`, and `deny` keys.

- **Director key:** Creating, editing, or deleting permission rules and updating permission settings require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** User-scope permissions follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs.

## Tips

- Start with **deny rules** for sensitive operations, then add specific allow rules.
- Use **domain filtering** on `WebFetch` to restrict which sites Claude Code can access.
- **Project-level rules** extend (do not replace) user-level rules.
- Use **`plan`** mode when you want Claude Code to propose changes without executing them, or **`default`** with explicit deny rules for sensitive projects.
