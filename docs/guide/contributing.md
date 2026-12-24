# Contributing

Thanks for your interest in contributing to Albiex Synth City. Pull requests and bug reports are welcome.

## Install and run locally

### Prerequisites

- **Backend:** Python 3.11+
- **Frontend and docs:** Node.js 22.12+ (running frontend unit tests requires Node.js 22.22.2+, 24.15+ or 26+)
- **Terminal client (`clients/synth/`, optional):** Go 1.26+
- **Android client (`clients/mobile/`, optional):** Flutter 3.38.5+, JDK 17

### Setup

1. Fork and clone the repository:

```bash
git clone https://github.com/<your-username>/synth-city.git
cd synth-city
```

2. Install dependencies for the backend, frontend and docs:

```bash
./scripts/install.sh
```

3. Start the backend (`http://localhost:8000`) and frontend dev server (`http://localhost:5173`):

```bash
./scripts/dev.sh
```

To run only one side:

```bash
# Backend only
cd backend && source venv/bin/activate && uvicorn app.main:app --reload --port 8000

# Frontend only
cd frontend && npm run dev
```

To build the production frontend (`frontend/dist`) and docs (`docs/.vitepress/dist`):

```bash
./scripts/build.sh
```

## Tests by area

Run the suites that match what you changed:

### Backend (`backend/`)

```bash
cd backend && source venv/bin/activate && pytest tests/
```

When changing fixture data, also verify fixtures:

```bash
backend/venv/bin/python scripts/factory-fixtures.py --check
```

For quick curl-based command API checks against a running backend:

```bash
bash backend/test_commands_api.sh
```

With sign-in on, or when the backend has an operator key, give that key in a file with mode 600: add `--operator-token-file <file>`. `BASE_URL` selects
another backend. `scripts/e2e-agent-mail-same-repo-codex.sh` takes the same option.

### Frontend (`frontend/`)

Install locked test dependencies with `npm ci` before running tests:

```bash
cd frontend && npm ci && npm test
```

### End-to-end (`frontend/`)

E2E tests use Playwright and Chromium:

```bash
cd frontend
npx playwright install --with-deps chromium
npm run e2e:typecheck
npm run e2e
```

`npm run e2e` runs `@active` journeys; `npm run e2e:pending` runs `@pending` journeys.

### Terminal client (`clients/synth/`)

Matches `.github/workflows/tui.yml`:

```bash
cd clients/synth
go vet ./...
go test -race -count=1 ./...
go build ./cmd/synth
```

### Android client (`clients/mobile/`)

Matches `.github/workflows/mobile.yml` (Flutter 3.38.5, JDK 17):

```bash
cd clients/mobile
flutter pub get --enforce-lockfile
flutter analyze --no-pub
flutter test --no-pub
flutter build apk --debug --no-pub
```

## Lint, type checks and repo guards

### Frontend

```bash
cd frontend
npm run lint              # ESLint
npm run check:dark-pairs  # Dark-mode colour pairing check
npm run build             # TypeScript (tsc -b) + Vite production build
```

### Repository and Python guards

`factory-checks.yml` runs these on every pull request:

```bash
python3 scripts/ci/old_names.py              # Rejects unclassified legacy runtime names
python3 scripts/sync-docs-changelog.py --check  # Verifies docs/changelog.md matches CHANGELOG.md
```

It also checks changed Python files for undefined names using Ruff (`ruff==0.14.10`) via `scripts/factory-static-check.py --base <base-sha>`.

## CI workflows and the docs-only fast path

GitHub Actions workflows live in `.github/workflows/`:

- `backend-tests.yml` — sharded backend pytest suites, full regression check and hosted real-sudo attach tests.
- `product-ci.yml` — frontend `npm ci`, lint, dark-pairs check, Vitest unit tests and production build.
- `e2e.yml` — Playwright E2E typecheck and sharded Chromium journeys.
- `factory-checks.yml` — rename old-name guard, changelog sync check and changed-Python undefined-names check.
- `tui.yml` — Go vet, race tests and build when `clients/synth/**`, shared fixtures or `tui.yml` change.
- `mobile.yml` — Flutter analyze, tests and debug APK build when `clients/mobile/**`, shared fixtures, brand assets or `mobile.yml` change.
- `codeql.yml` — CodeQL security analysis (ignores `docs/**` and `*.md`).
- `release.yml` — manual release workflow (builds frontend, Go TUI binaries with checksums, and signed Android APK; creates the GitHub release).

**Non-product fast path (`scripts/ci/docs_only.py`):** Pull requests whose changed files are strictly under `docs/`, `clients/mobile/`, `clients/synth/`, or root-level `*.md` skip the expensive frontend and E2E suites while required jobs still finish `success`. The detector inspects both sides of file renames. Pushes, workflow edits, and any incomplete or failed file lookup run the full product suites.

**Backend test selection (`scripts/ci/backend_areas.py`):** The `Backend test scope` job runs the selector and its map (`backend_areas.json`) from the pull request's **base** commit. It picks one of three modes. `project` runs only the project-wide tests, for changes that no backend test reads. `backend` runs every test except the upgrade tests that read no current repository file. `all` runs the full suite. The required check keeps its name, and its log and summary name the test files left out and why.

The full suite runs when any of these is true:

- the event is a push (every push keeps its own run; only a newer run of the same pull request cancels an older one);
- the base has no selector, or the selector fails or reports nothing;
- the pull request changes the selector or its map, a workflow file, the test configuration (`conftest.py`, `pyproject.toml`, requirements or lock files), an upgrade-relevant file, or a file that the map does not know;
- the list of changed files is incomplete.

A pull request can still edit a workflow file, and the workflow of a pull request run comes from that pull request. The selection does not protect against this: the verifier checks every workflow change by hand. A green reduced run on a pull request is not a full-suite result.

## Code style and project structure

### Frontend

- TypeScript strict mode (`noUnusedLocals`, `noUnusedParameters`) with path alias `@/*` → `./src/*`.
- Tailwind CSS 4 + shadcn/ui; follow the theme colour roles (`--primary` for actions/links, `--success` for healthy/completed/read-only, `--warning` for attention/review, `--accent` for raised surfaces) and shared helpers (`CLICKABLE_CARD`, `MODAL_SIZES`, `MarkdownRenderer`).
- Each feature lives under `frontend/src/features/<name>/` with its page, sub-components, `api.ts` and `types.ts`, registered in `frontend/src/App.tsx`.

### Backend

- Python type hints, async/await patterns and Pydantic v2 models.
- Dependencies are locked in `backend/uv.lock` and exported to `backend/requirements.txt`.
- Register new route modules in `backend/app/api/v1/router.py` and declare their read/write rules in `read_authority.py` and `route_authority.py`.

## Commit messages

Use Conventional Commits:

```text
<type>(<optional-scope>): <short imperative summary>
```

Common types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`. Example: `docs(guide): update architecture and contributing guides`.

## Documentation site and website sync

Documentation uses VitePress under `docs/` (`docs/.vitepress/config.ts`).

- **Run locally:** `./scripts/docs-dev.sh` (serves at `http://localhost:5174/docs/`).
- **Build and verify:**

```bash
cd docs
npm run check:changelog
npm run build
```

Never edit `docs/changelog.md` directly — edit root `CHANGELOG.md` and run `python3 scripts/sync-docs-changelog.py` (also run automatically by `npm run build` via `prebuild`).

**How the public website syncs docs:** The website repository (`albiexai/synth-city-website`) pulls built documentation and `ROADMAP.md` from `albiexai/synth-city` via its manual `sync-docs.yml` workflow. For `docs/`, the workflow accepts a release tag (for example `v4.6.0`) or a full 40-character commit SHA on `master` (the branch name `master` is refused). It builds `docs/` with locked dependencies, audits the output for zero external requests and valid links, and pushes a sync branch for review; merging to the website's `master` deploys the site.

## Release steps

1. Add the `## [X.Y.Z]` section to `CHANGELOG.md` **first**.
2. Run the version sync script:

```bash
./scripts/bump-version.sh X.Y.Z
```

This updates `VERSION`, `frontend/package.json`, `frontend/package-lock.json`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/app/config.py`, `clients/mobile/pubspec.yaml`, and `clients/mobile/lib/app_version.g.dart`, and regenerates `docs/changelog.md` from `CHANGELOG.md`. (The Go TUI embeds `VERSION` via linker flag during `make release`.) If you run `bump-version.sh` before adding the changelog section, it warns and leaves `docs/changelog.md` untouched — add the section and run the script again.

3. Open and merge the release PR, tag the release commit, and run `.github/workflows/release.yml` to build and publish the release artifacts.

## Reporting issues

Found a bug or have a feature idea? [Open an issue](https://github.com/albiexai/synth-city/issues) and include what you expected to happen, what actually happened and steps to reproduce.

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
