# Output Styles

Configure custom output formatting to shape how Claude Code responds at **Harnesses → Claude Code → Output styles** (`/harnesses/claude-code/output-styles`). This native page is Claude Code only.

## Overview

Output styles are markdown files with formatting instructions that control Claude Code's response style — conciseness, verbosity, markdown flavor, code block preferences, and tone.

## How to Use

### Browsing Styles

The Output Styles page lists all configured styles with name, description, and scope badge. Stat cards show total styles and how many have **Keep Coding Instructions** enabled.

### Creating a Style

Click **New Style** to open the 3-step wizard:

1. **Name & Scope** — enter a style name (lowercase letters, numbers, and hyphens only), choose scope (`user` or `project`), and add an optional description
2. **Options** — toggle **Keep Coding Instructions** if you want Claude Code to retain its default coding instructions alongside the style
3. **Instructions** — write markdown formatting instructions

### Style Format

Styles use YAML frontmatter in markdown files:

```yaml
---
description: Concise technical responses
keep-coding-instructions: true
---
- Be concise and direct
- Use bullet points over paragraphs
- Include code examples when helpful
- Skip pleasantries and filler
```

| Property | Description |
|----------|-------------|
| `description` | Short description of the style |
| `keep-coding-instructions` | Preserve default coding-related instructions when this style is active |

## Configuration and Access

| Location | Scope |
|----------|-------|
| `~/.claude/output-styles/` | User styles |
| `<project>/.claude/output-styles/` | Project styles |

- **Director key:** Creating, updating, or deleting output styles requires the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** User-scope output styles follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs.

## Tips

- Enable **Keep Coding Instructions** to preserve code quality and formatting rules while changing response tone.
- Use project-scoped styles to enforce consistent output formatting within a team.
