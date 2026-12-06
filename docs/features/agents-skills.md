# Agents & Skills

Create custom Claude Code subagents at **Harnesses → Claude Code → Agents** (`/harnesses/claude-code/agents`) and discover or inspect reusable skills at **Harnesses → Claude Code → Skills** (`/harnesses/claude-code/skills`). Both native pages are Claude Code only.

## Agents

Agents are custom subagent definitions with specialized system prompts, tool permissions, skill references, and optional persistent memory scopes, invoked through Claude Code's `Task` tool.

### Browsing Agents

The Agents page shows all agents grouped by scope (user, project, plugin) with stat cards. Each agent card displays the name, description, scope badge, and configured tools.

### Creating an Agent

Click **New Agent** to open the 5-step wizard:

1. **Name & Scope** — enter the agent name, optional description, and scope (`user` or `project`)
2. **Tools** — select allowed tools (`Read`, `Write`, `Edit`, `Bash`, `Glob`, `Grep`, `WebFetch`, `Task`, `TodoWrite`, `NotebookEdit`, `LSP`)
3. **Model** — choose the Claude model alias (`sonnet`, `opus`, `fable`, or `haiku`)
4. **Advanced** — optionally set disallowed tools, permission mode (`default`, `acceptEdits`, `dontAsk`, `bypassPermissions`, `plan`), attached skills, and memory scope (`none`, `local`, `project`, `user`)
5. **System Prompt** — write the markdown system prompt

### Agent Configuration

Agents are stored as markdown files with YAML frontmatter:

```yaml
---
description: Code review specialist
tools: Read, Grep, Glob
disallowed-tools: Write, Bash
permission-mode: default
model: sonnet
skills: code-review, testing
memory: user
---
Review code for quality, security, and maintainability.
```

| Property | Description |
|----------|-------------|
| `tools` | Allowed tools list |
| `disallowed-tools` | Blocked tools list |
| `permission-mode` | Permission level (`default`, `acceptEdits`, `dontAsk`, `bypassPermissions`, `plan`) |
| `model` | Claude model alias (`sonnet`, `opus`, `fable`, `haiku`) |
| `skills` | Skills the agent can use |
| `hooks` | Lifecycle hooks (`command` or `prompt` type) |
| `memory` | Persistent memory scope (`none`, `local`, `project`, `user`) |

### Storage

| Location | Scope |
|----------|-------|
| `~/.claude/agents/` | User agents |
| `<project>/.claude/agents/` | Project agents |

---

## Skills

Skills are reusable knowledge and workflow modules — markdown files (or `<skill-name>/SKILL.md` directories) with metadata that extend Claude Code's capabilities.

### Browsing Skills

The Skills page (`/harnesses/claude-code/skills`) has two tabs:

- **Installed** — skills on your system (grouped by user, project, and plugin) with dependency status badges and search
- **Discover** — browse and install from the [skills.sh](https://skills.sh) registry

Each skill card shows the name, description, scope badge, dependency status, and quick tags (`Fork`, `{N} tools`, and `Hidden` when `user-invocable` is `false`). Clicking a skill opens its detail view with full metadata (including `disable-model-invocation`), supporting files, and dependency installation.

### Skill Metadata

Skills use YAML frontmatter:

```yaml
---
name: code-review
description: Review code for quality issues
version: 1.0.0
allowed-tools: Read, Grep, Glob
user-invocable: true
argument-hint: "path to review"
---
```

| Property | Description |
|----------|-------------|
| `allowed-tools` | Tools the skill can access |
| `user-invocable` | Whether users can call it directly as `/skill-name` |
| `argument-hint` | Hint text for skill arguments |
| `context` | Execution context (for example, `fork` to run in a subagent) |
| `disable-model-invocation` | Prevent Claude Code from auto-invoking the skill |

### Storage

| Location | Scope |
|----------|-------|
| `~/.claude/skills/` | User skills |
| `<project>/.claude/skills/` | Project skills |

## Access and Scope

- **Director key:** Creating, updating, or deleting agents, installing skill dependencies, and installing skills from the registry require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** Reading user-scope agents and skills (and writing user-scope agents) follows the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs. CLI-backed global skill installs from the **Discover** tab (`npx -y skills add ... --global`) run as the controller user in the controller's home directory.

## Tips

- **Plugin agents** are read-only, and **installed skills** across all scopes are view/install-only in the UI (edit or remove skill files directly on disk).
- Skills show dependency status (green = satisfied, amber = missing) to help troubleshoot missing binaries or packages.
- Agents can reference installed skills in their frontmatter to compose capabilities.
