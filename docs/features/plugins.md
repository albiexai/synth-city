# Plugins

Browse, install, enable/disable, and update plugins under **Harnesses → Claude Code → Plugins** (`/harnesses/claude-code/plugins`) and inspect/manage Codex plugins under **Harnesses → Codex → Plugins** (`/harnesses/codex-cli/plugins`). The other six registered harnesses do not have native Plugins UI pages.

## Overview

For **Claude Code**, plugins extend the harness with commands, skills, agents, MCP servers, and hooks. The Claude Code Plugins page has three tabs plus a **Manage Marketplaces** panel:

- **Installed** — manage installed plugins
- **Marketplace** — browse and install from configured marketplaces
- **All Available** — search across all configured marketplaces

For **Codex CLI**, the page switches to **Codex Plugins** (see [Codex CLI](#codex-cli) below).

## How to Use (Claude Code)

### Viewing Installed Plugins

The **Installed** tab shows plugin cards with:

- Plugin name, version, and source badge
- Category and scope (`user`, `project`, or `local`)
- Component summary (commands, skills, agents, etc.)
- Enable/disable toggle
- Update indicator when a newer version is detected

Filter installed plugins by status (enabled/disabled), update availability, or source.

### Installing Plugins

1. Switch to the **Marketplace** tab (or click **Manage Marketplaces** to add or refresh a marketplace)
2. Select a marketplace from the dropdown
3. Browse or search for plugins
4. Click a plugin card to preview its README and details
5. Click **Install** to open the install wizard
6. Choose installation scope (`user`, `project`, or `local`)
7. Wait for installation to complete

### Updating and Bulk Operations

The **Installed** tab action bar supports:

- **Check Updates** — scan installed plugins for newer versions
- **Update All** — update all outdated plugins at once (also available in the page header when updates are detected)
- **Enable All** / **Disable All** — toggle all installed plugins
- Individual update buttons on cards that have updates available

## Configuration and Access

| Location | Scope |
|----------|-------|
| `~/.claude/plugins/` | User plugins |
| `<project>/.claude/plugins/` | Project plugins |
| `~/.claude/settings.json` → `enabledPlugins` | Enable/disable state |

Marketplace URLs are configured through **Manage Marketplaces** and stored in Claude Code settings.

- **Director key:** Installing, updating, toggling, removing plugins, and modifying marketplaces require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** Claude Code Plugins follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs. Codex Plugins operate on the controller user's `$CODEX_HOME`.

## Codex CLI

At `/harnesses/codex-cli/plugins`, **Codex Plugins** uses the Codex CLI command surface:

- Inventory comes from `codex plugin list`, showing installed and available plugin rows together
- Install and remove actions are enabled when the installed Codex CLI exposes supported commands
- Enable and disable actions are shown as unsupported when the installed CLI does not expose a stable contract for them
- Raw plugin output is retained only after redacting secret-like values

Claude Code Plugins remains the source of truth for Claude plugin enable/disable, marketplace browsing, updates, and settings-backed plugin state.

## Tips

- **Local plugins** can be uninstalled; marketplace plugins support enable/disable and updates.
- Plugin cards show component counts so you can see what a plugin provides at a glance.
- Plugins can provide their own MCP servers — check the detail view for MCP badges.
