# Commands

Create, manage, and organize custom slash commands for Claude Code at **Harnesses → Claude Code → Slash commands** (`/harnesses/claude-code/commands`). This native page is Claude Code only.

## Overview

Slash commands are markdown files that Claude Code executes when you type `/command-name`. Albiex Synth City lets you browse available commands across user, project, and plugin scopes, create new ones with a guided wizard, and edit existing ones.

## How to Use

### Browsing Commands

The Slash Commands page shows all available commands grouped by scope:

- **User** — global commands in `~/.claude/commands/`
- **Project** — project-specific commands in `<project>/.claude/commands/`
- **Plugin** — commands provided by installed plugins (read-only)

Use the search bar to filter by name, description, or content. Stats at the top show counts per scope.

### Creating a Command

Click **Add Command** to open the 4-step wizard:

1. **Name & Namespace** — enter the command name and optional namespace (for example, `tools:analyze` becomes `/tools:analyze`)
2. **Scope** — choose `user` (global) or `project` (version-controlled)
3. **Frontmatter** — add a description and select allowed tools
4. **Content** — start from a built-in template (`blank`, `review`, `test`, `explain`, `refactor`, `debug`) or write custom markdown

### Editing Commands

Click a command card to view its details, then click **Edit** to modify the description, allowed tools, or markdown content.

### Allowed Tools

Commands can restrict which tools they use via the `allowed-tools` YAML list in frontmatter:

```yaml
---
description: Run the test suite
allowed-tools:
  - Bash
  - Read
---
Run all tests and report results.
```

The **Add Command** wizard offers 8 core tools (`Read`, `Write`, `Edit`, `Bash`, `Glob`, `Grep`, `WebFetch`, `Task`). When editing an existing command, the editor exposes all 15 built-in tools: `Read`, `Write`, `Edit`, `Bash`, `Glob`, `Grep`, `WebFetch`, `Task`, `LSP`, `Skill`, `AskUserQuestion`, `TodoWrite`, `NotebookEdit`, `EnterPlanMode`, and `ExitPlanMode`.

## Configuration and Access

| Location | Scope | Description |
|----------|-------|-------------|
| `~/.claude/commands/` | User | Global commands |
| `<project>/.claude/commands/` | Project | Project-specific commands |

Commands are stored as `.md` files. Namespaces map to subdirectories: `tools:analyze` → `commands/tools/analyze.md`.

- **Director key:** Creating, updating, or deleting commands requires the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Registered projects only:** Project-scoped command requests only accept project folders registered in Synth City; unregistered paths return `403 project_not_registered`.
- **Global scope:** User-scope commands follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs.

## Tips

- **Plugin commands** are read-only — you can view them but not edit or delete them.
- **Namespaces** help organize large command libraries (for example, `git:hooks`, `tools:lint`).
- Use `allowed-tools` to restrict what a command can do for security.
