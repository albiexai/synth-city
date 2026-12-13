# Memory

View and edit Claude Code's memory hierarchy — `CLAUDE.md` files, path-scoped rules, auto-memory, and `@path` imports — at **Harnesses → Claude Code → Memory (CLAUDE.md)** (`/harnesses/claude-code/memory`). This native page is Claude Code only.

## Overview

Claude Code uses a layered memory system where instructions are loaded from multiple files at different scopes. The Memory page provides four tabs:

- **Hierarchy** — `CLAUDE.md` files across all scopes
- **Rules** — path-scoped rule files in `.claude/rules/`
- **Auto Memory** — session-generated memory files
- **Imports** — dependency tree of `@path` references

## How to Use

### Memory Hierarchy

The **Hierarchy** tab shows `CLAUDE.md` files organized by scope:

| Scope | File | Description |
|-------|------|-------------|
| **Managed** | `/etc/claude-code/CLAUDE.md` | Organization-wide policy (read-only) |
| **User** | `~/.claude/CLAUDE.md` | Personal preferences and global instructions across all projects |
| **Project** | `CLAUDE.md` or `.claude/CLAUDE.md` | Team-shared project instructions |
| **Local** | `CLAUDE.local.md` | Personal project-specific overrides at the project root (not committed) |

Click any memory file card to open the editor with markdown preview. Quick-create buttons let you create missing `user`, `project`, or `local` files.

### Rules

Rules are markdown files in `<project>/.claude/rules/` with optional path-scoped frontmatter:

```yaml
---
description: TypeScript formatting rules
paths:
  - "src/**/*.ts"
  - "src/**/*.tsx"
---
Use strict TypeScript. No `any` types.
```

Rules only apply when working on files matching the specified paths.

### Auto Memory

Session-based memory files that Claude Code auto-generates, stored in `~/.claude/projects/{project}/memory/`. These persist learnings and preferences across sessions for the active project.

### Imports

The **Imports** tab shows the dependency tree of `@path` references across memory files:

```markdown
<!-- In CLAUDE.md -->
@./docs/coding-standards.md
@~/.claude/global-rules.md
```

Import syntax (Synth City's file-read allowlist permits `.md` files under `~/.claude/`, registered project roots, or `/etc/claude-code/CLAUDE.md`):
- `@./relative/path` — relative to current file
- `@~/.claude/path` — under your Claude configuration directory
- `@/absolute/path` — absolute path inside an allowlisted directory

The import viewer detects circular references and shows them as warnings.

## Configuration and Access

Memory files are standard markdown read from and written to the filesystem under allowlisted paths.

- **Director key:** When `OPERATOR_TOKEN` is configured in `backend/.env`, all memory writes **and** file-content reads (`GET /api/v1/memory/file` and `GET /api/v1/memory/imports`) require the Director key (`X-Synth-City-Operator-Token`). With sign-in on, a signed-in admin or the emergency key can do both.
- **Registered projects only:** Project-scoped memory, rules, and auto-memory routes only accept project folders registered in Synth City; unregistered paths return `403 project_not_registered`.
- **Global scope:** User-scope `CLAUDE.md` and auto-memory follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs.

## Tips

- **Local files** (`CLAUDE.local.md` at the project root) are for personal overrides — add them to `.gitignore` so they are not committed.
- **Managed files** (`/etc/claude-code/CLAUDE.md`) are read-only.
- Use **Rules** with `paths` globs to scope instructions to specific parts of a repository.
- **Auto Memory** files are auto-generated — edit them to correct or refine Claude Code's learned preferences.
