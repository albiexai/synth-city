# Folders

Manage the local directories that project-scoped **Harnesses** pages can inspect and configure.

## Route and Purpose

- **Route:** `/harnesses/folders` (page heading: **Folders Synth City knows about**; legacy `/projects` redirects here).
- **Per-page project scoping:** Project-scoped Harness list pages (`Configuration`, `MCP servers`, `Plugins`, `Slash commands`, `Hooks`, `Permissions`, `Agents`, `Skills`, `Memory (CLAUDE.md)`, `Backup & restore`, `Output styles`, `Plans`, plus the Claude Code harness summary page) each carry their own **Project** selector stored in that page's URL (`?project=<path>`). Detail views (such as an individual plan page) omit the selector. Selecting a project on one page does not overwrite another browser tab or page.
- **Team folders vs. registered folders:** That harness's team members' repository folders appear automatically in its **Project** selector under **Team members' folders**, and you can add other folders on `/harnesses/folders` (or inline via **Add a folder…** in any page's Project selector). Note that team folders are not automatically added to the backend `projects` table — to satisfy backend `registered_project` / file-allowlist checks on protected endpoints, explicitly add the folder via `/harnesses/folders` (or `POST /api/v1/projects`).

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
- **Director key for non-`GET` endpoints (`ROUTE_GUARD`):** All non-`GET` routes on `/api/v1/projects*` — including `POST /api/v1/projects/discover`, adding (`POST /api/v1/projects`), updating active state (`PUT`/`DELETE /api/v1/projects/active`), and removing (`DELETE /api/v1/projects/{project_id}`) — require `X-Synth-City-Operator-Token` whenever `OPERATOR_TOKEN` is configured in `backend/.env`. With sign-in on, a signed-in admin or the emergency key can make these changes, and the `GET` routes need an admin.
- **Cross-router `registered_project` & path-allowlist guards:** Registering a folder in `/harnesses/folders` (stored in the `projects` table) satisfies the `registered_project` guard on [Commands](/api/commands), [Memory](/api/memory) hierarchy/rules/auto-memory, and [Backup](/api/backup) plan/restore (`403 project_not_registered` otherwise), and satisfies the `registered_project_paths` file allowlist on `GET /api/v1/config/raw`, `GET`/`PUT`/`DELETE /api/v1/memory/file`, and `GET /api/v1/memory/imports` (`403 path_not_allowed` otherwise). Team member folders are not automatically registered in `projects` unless explicitly added here.

## Related Documentation

- [Projects API](/api/projects)
- [Harnesses](/features/harnesses)
- [Config](/features/config)
