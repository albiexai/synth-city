# Folders

Manage the local directories that project-scoped **Harnesses** pages can inspect and configure.

## Route and Purpose

- **Route:** `/harnesses/folders` (page heading: **Folders Synth City knows about**; legacy `/projects` redirects here).
- **Per-page project scoping:** Project-scoped Harness pages (`Configuration`, `MCP servers`, `Plugins`, `Slash commands`, `Hooks`, `Permissions`, `Agents`, `Skills`, `Memory`, `Backup & restore`, `Output styles`, `Plans`, and the harness summary page) each carry their own **Project** selector stored in that page's URL (`?project=<path>`). Selecting a project on one page does not overwrite another browser tab or page.
- **Automatic team folders:** Team members' repository folders automatically appear in every page's **Project** selector under **Team members' folders**. You only need to add a folder on `/harnesses/folders` (or inline via **Add a folder…** in any page's Project selector) when it is not already used by a team.

## Discovering and Adding Folders

1. Click **Discover Projects** in the top-right header (or **Hide Discovery** to close the panel).
2. Enter a directory path inside the controller user's home directory (`~`), or click the folder button to open the directory browser modal (`GET /api/v1/projects/browse`).
3. Click **Search** (`POST /api/v1/projects/discover`) to scan the chosen directory and its immediate non-hidden subdirectories. Discovered folders are badged by source:
   - **Configured** — contains a `.claude/` directory or `.mcp.json` file.
   - **Session History** — matches an existing folder under `~/.claude/projects/`.
   - **Folder** — regular subdirectory without Claude metadata, so you can track any repository folder.
4. Click **Add** on an individual folder or **Add All** to register every discovered folder.

You can also add any folder directly from any project-scoped Harness page by choosing **Add a folder…** in its **Project** selector and entering the folder path.

## Managing Added Folders

The **Added folders** card lists every manually tracked folder with its path, `Created` timestamp, `Last accessed` timestamp, and a **Remove** button. Removing a folder only stops tracking it in Albiex Synth City — it never deletes files on disk.

## Security and Registered-Project Enforcement

- **Home-directory containment:** All folder paths passed to add, discover, and browse operations have symlinks resolved (`os.path.realpath`) and must stay within the controller user's home directory (`403 Path must be within your home directory` otherwise).
- **Director key for writes:** Adding or removing tracked folders uses `SETTINGS_WRITES` — writes require `X-Synth-City-Operator-Token` whenever `OPERATOR_TOKEN` is configured in `backend/.env`.
- **Cross-router `registered_project` guard:** Project-scoped endpoints in [Memory](/api/memory), [Commands](/api/commands), and [Backup](/api/backup) plan/restore verify that the requested `project_path` is a registered project (returning `403 project_not_registered` for unregistered paths). Registering a folder here satisfies that check.

## Related Documentation

- [Projects API](/api/projects)
- [Harnesses](/features/harnesses)
- [Config](/features/config)
