# Albiex Synth City

Web app for managing Claude Code configurations, MCP servers, commands, plugins, hooks, and permissions.

## Commands

```bash
# Install
./scripts/install.sh             # Setup venv, install deps, create dirs (requires Python 3.11+, Node 22.12+)

# Development
./scripts/dev.sh                 # Start both backend + frontend servers
cd backend && source venv/bin/activate && uvicorn app.main:app --reload --port 8000  # Backend only
cd frontend && npm run dev       # Frontend only (port 5173)

# Build
./scripts/build.sh               # Production frontend build → frontend/dist
cd frontend && npm run build     # Same as above

# Test
cd backend && source venv/bin/activate && pytest tests/  # Python tests
cd frontend && npm ci && npm test                       # Install and run frontend tests
bash backend/test_commands_api.sh                         # Curl-based API tests

# Lint
cd frontend && npm run lint      # ESLint

# Version
./scripts/bump-version.sh <X.Y.Z>  # Set the version in VERSION, package.json, pyproject.toml and the lock files; sync docs/changelog.md
```

## Architecture

```
backend/                  # FastAPI + async SQLAlchemy + aiosqlite
├── app/
│   ├── main.py          # FastAPI app, CORS, lifespan
│   ├── config.py        # pydantic-settings (defaults in code, no .env required)
│   ├── database.py      # Async SQLAlchemy engine + session
│   ├── api/v1/          # Route modules (router.py aggregates all)
│   ├── models/          # database.py (ORM), schemas.py (Pydantic)
│   ├── services/        # Business logic (factory, GitHub dispatch/verification, Agent Mail, teams, …)
│   └── utils/           # Path, file, repo and process helpers

frontend/                 # React 19 + Vite + TypeScript + shadcn/ui
├── src/
│   ├── App.tsx          # Routes
│   ├── features/        # Feature modules (each with page + components + API + types)
│   ├── components/      # layout/, shared/, ui/ (shadcn components)
│   ├── hooks/           # Shared data hooks (useApi, …)
│   ├── contexts/        # App-wide contexts (project, theme, provider, sidebar, dashboard)
│   ├── types/           # Shared TypeScript types
│   └── lib/             # api.ts, constants.ts, utils.ts
```

### API Routes

All under `/api/v1/`; `backend/app/api/v1/router.py` is the authoritative list.

## Key Decisions

- **Backend**: FastAPI + async SQLAlchemy + aiosqlite + SQLite
- **Frontend**: React 19 + Vite 8 + TypeScript + Tailwind CSS 4 + shadcn/ui
- **Database**: SQLite defaults to `./synth_city.db` relative to the backend working directory
- **API**: RESTful `/api/v1/`, Vite proxies `/api` → `http://localhost:8000`
- **CORS**: `localhost:5173`

## Code Style

- **Frontend**: ESLint + TypeScript strict mode (`noUnusedLocals`, `noUnusedParameters`). Path alias `@/*` → `./src/*`
- **Backend**: Type hints throughout, async/await patterns, pydantic models for validation

## UI Conventions

- **Clickable cards**: All clickable Card components must use the `CLICKABLE_CARD` constant from `@/lib/constants`. This gives a consistent `border-2 hover:border-primary/50` Signal Orange border hover effect, plus `cursor-pointer`, `transition-colors`, and `focus-visible:ring-2` for keyboard a11y. Action buttons inside clickable cards must use `e.stopPropagation()` and keyboard handlers must support Enter/Space.
- **Theme colour roles**: Use `--primary` (Signal Orange) for user actions, links, active navigation indicators, and armed `Interactive` bridge controls; `--success` (AI Teal) for healthy, running, in-progress, or completed states and safe `Read-only` bridge mode; `--warning` (Director Amber) for Director attention and review; and `--accent` for quiet tinted raised surfaces (warm stone in light mode, Blue-Hour navy in dark mode).
- **Modal sizes**: Use `MODAL_SIZES.SM`, `MODAL_SIZES.MD`, or `MODAL_SIZES.LG` from `@/lib/constants` for dialog sizing.
- **Markdown rendering**: Use `<MarkdownRenderer>` from `@/components/shared/MarkdownRenderer` for read-only markdown display. Use `<MarkdownPreviewToggle>` from `@/components/shared/MarkdownPreviewToggle` for editable markdown with Edit/Preview tabs.

## CI/CD

GitHub Actions workflows in `.github/workflows/`:
- `backend-tests.yml`, `e2e.yml`, `product-ci.yml`, `factory-checks.yml` — the PR and push checks
- `codeql.yml` — CodeQL security analysis
- `release.yml` — Manual release (builds frontend, creates GitHub release)
- The Claude Code workflow (`claude.yml`, which ran on `@claude` mentions) was removed on 2026-11-13, until the Claude GitHub App is installed on the `albiexai` organisation. Restore it from git history (`git log -- .github/workflows/claude.yml`) when the app is installed.
- Pull requests limited to `docs/`, root Markdown, `clients/mobile/`, `clients/synth/`, or `clients/whatsapp/` skip the expensive frontend and e2e steps. The required jobs still finish `success`. The detector in `scripts/ci/docs_only.py` checks both sides of renames. Pushes, workflow edits and uncertainty run the product suites.
- The backend jobs choose their tests with `scripts/ci/backend_areas.py` from the base commit of the pull request: only the project-wide tests, everything but most upgrade tests, or the full suite. Any doubt and every push run the full suite. A reviewer checks every workflow change by hand.
- `mobile.yml` runs the Android checks and `tui.yml` vets, race-tests and builds the Go client. Each workflow runs when its client or workflow file changes.

## Gotchas

- No `.env` file needed — all config has defaults in `backend/app/config.py`
- The default database is `./synth_city.db` relative to the backend working directory.
- First-start upgrade handles the previous database location; retain existing data during upgrades.
- Run `npm ci` in `frontend/` before `npm test`. This installs the locked test dependencies.
- Backend dependencies are locked in `backend/uv.lock` and exported to `backend/requirements.txt`.
- Backups stored in `~/.albiex-synth-city/backups/`
- Release steps: add the `## [X.Y.Z]` section to `CHANGELOG.md` first, then run `./scripts/bump-version.sh X.Y.Z`. It sets every version field and regenerates `docs/changelog.md`, so the release-version test (`VERSION` must match the newest changelog section) and the docs changelog check both pass with no other edit. Bumping first only warns: add the section, then run the script again.
