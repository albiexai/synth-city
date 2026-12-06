# Plugins

Browse, install, enable/disable, and update plugins under **Harnesses → Claude Code → Plugins** (`/harnesses/claude-code/plugins`) and inspect/manage Codex plugins under **Harnesses → Codex CLI → Plugins** (`/harnesses/codex-cli/plugins`). The other six registered harnesses do not have native Plugins UI pages.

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
6. Choose installation scope (`user`, `project`, or `local`) *(note: `POST /api/v1/plugins/install` currently delegates scope handling directly to `claude plugin install <name>`)*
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
| `~/.claude/plugins/` | User plugins, `installed_plugins.json`, `known_marketplaces.json`, `marketplace_settings.json`, and cloned `marketplaces/` |
| `<project>/.claude/plugins/` | Project plugins |
| `~/.claude/settings.json` → `enabledPlugins` | Enable/disable state |

Marketplace registries are tracked in `~/.claude/plugins/known_marketplaces.json` (with auto-update preferences in `~/.claude/plugins/marketplace_settings.json`), managed through **Manage Marketplaces**.

- **Director key:** Installing, updating, toggling, removing plugins, and modifying marketplaces require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured.
- **Global scope:** Reading user-scope plugins and toggling `enabledPlugins` follow the **Global scope of** selector (`X-Harness-Scope-User`) on two-user installs, while CLI-backed Claude plugin and marketplace commands run as the controller user in the controller's home directory. Codex Plugins operate on the controller user's `$CODEX_HOME`.

## Codex CLI

At `/harnesses/codex-cli/plugins`, **Codex Plugins** uses the Codex CLI command surface:

- Inventory comes from `codex plugin list`, showing installed and available plugin rows together
- Install and remove actions are enabled when the installed Codex CLI exposes supported commands
- Enable and disable actions are shown as unsupported when the installed CLI does not expose a stable contract for them
- Raw plugin output is retained only after redacting secret-like values

Claude Code Plugins remains the source of truth for Claude plugin enable/disable, marketplace browsing, updates, and settings-backed plugin state.

## Tips

- Installed marketplace plugins (tracked in `~/.claude/plugins/installed_plugins.json`) can be enabled/disabled, updated, or uninstalled (from the **Marketplace** tab); standalone local plugin directories are managed directly on disk.
- Plugin cards show up to 3 component name badges plus `+N`; open **Plugin Details** to see full numeric component counts.
- Plugins can provide their own MCP servers — check the detail view for MCP badges.
