# Deck E2E journeys

The E2E journeys drive the built Deck UI in Chromium against an isolated Deck instance. They use synthetic seed data. They use no real agents, no real credentials and no network except the local instance.

## Terms

| Term | Meaning |
|---|---|
| Journey | One Playwright test in `e2e/<gate>/*.spec.ts`. |
| Gate | A milestone check, for example `g0`. The directory name is the gate. |
| `@active` | A journey that must pass. The required `e2e` CI job runs it. |
| `@pending` | A journey under development. Run the optional `pending` lane to see its results. |
| Instance | The backend and the built UI that `scripts/e2e-instance.sh` starts. |

## Feature map

Update [`feature-map.json`](feature-map.json) when a feature directory, route pattern in `src/App.tsx`, or `NativeSurface` changes. Use the full route pattern, including parent paths for nested routes. An index route uses its parent's pattern. Name specs relative to `frontend/e2e`, for example `lane-a/work-list.spec.ts`.

Use `gap` to describe missing coverage tracked under #1579. An entry may include active specs and a gap when those specs cover only part of the flow. A redirect or navigation test can cover a route without covering the destination's main action.

The required `e2e` job checks the map against the candidate source and the active journey manifest. It rejects missing or stale entries and specs absent from the active collection.

## The two projects

A spec runs in one of two Playwright projects. Each project has its own instance.

| Project | Instance | Specs |
|---|---|---|
| `signed-in` | Sign-in is required (`E2E_SIGNIN_REQUIRED=1`). | The list in [`signed-in-specs.ts`](signed-in-specs.ts). |
| `chromium` | Sign-in is off. | All others. |

Add a new spec to the list, unless it is about a factory with sign-in off.

The fixture option `person` says whose credential the page has. It is stored once, before the first page load of each tab. In `signed-in` it is `admin`. To use another person: `test.use({ person: 'member' })`.

| Person | Credential |
|---|---|
| `admin` | The session of `e2e-admin`, who directs every seeded team. |
| `member` | The session of `e2e-member`, who directs no team. |
| `key` | The Director key. A page with only the key sends its first reads without it, gets a 401 and repeats them. The guard reports that. |
| `nobody` | None. |

- `page.request` and `request` send no credential of the person. A page of `browser.newContext()` has none either. To read with the admin's session, pass `AS_ADMIN` from `support/person.ts`, and assert that the answer is `ok`: a refused read must not pass as an empty list.
- Do not end a seeded session: no "Sign out", and no "Sign out everywhere" for these two people. Later journeys use the same session. `lane-f/local-signin.spec.ts` signs in with a session of its own.

## The isolated instance

`scripts/e2e-instance.sh` does these steps:

1. It makes a temporary root with a `.deck-e2e-root` marker. `HOME`, the database and the private tmux socket are in it.
2. It writes fake harness binaries (`claude`, `codex`, `copilot`, `opencode`, `pi`) from `scripts/e2e/fake-harness.sh`. Each one answers `--version`, returns at once for probes, and echoes its input in a terminal. A fake `gh` always fails. A `tmux` shim always passes the private socket.
3. It runs the seed, the backend and tmux with an allowlisted environment (`env -i`). `PATH` is the fake binaries and the system directories only. `SYNTH_CITY_URL` is the instance itself.
4. It proves that tmux is private: a probe session must show the private socket, no other session and the instance `HOME`.
5. It builds `frontend/dist`, unless `E2E_SKIP_BUILD=1`.
6. It writes the seed database with `scripts/e2e/seed.py`. The seed starts four fake panes for the "Release crew" team in the private tmux server. It always creates the admin and the member, with one session each, and stores only the digests of the sessions.
7. It starts the backend on `127.0.0.1:$E2E_PORT` from the temporary root, so no `.env` file loads. The backend serves the UI on the same origin. The backend reports the instance root and the run token on `/health` (only on a test instance).
8. With `E2E_SIGNIN_REQUIRED=1`, it also writes `run/sign-in` into the root. That script runs the sign-in command with the instance's own environment. The command prints a one-time code, and only in a terminal. Never let a code reach a step title, a message or a trace. Playwright also logs each address that a page opens while it waits for a locator.
9. On exit, it stops the backend, kills only the private tmux server and removes only a marked root.

The instance sets `TEST_INSTANCE=1`. The backend does not start the dispatch scheduler or run the start-up relay cleanup.

All GitHub HTTP calls fail as connection errors and open no socket. A separate offline campaign client reads fixed milestones from the seed.

Only the test-instance campaign poll fills the campaign cache. Observations expire after 60 seconds. The poll also stores a reading for every seeded scope, idle ones too, which no page shows yet. It opens no socket and changes no other stored rows.

The live duplicate-name `Retired crew` has one not-started milestone issue. `Release crew` has an unavailable backlog. `Quiet team` keeps its idle state.

`Chain crew` is for the chain view. Its repository `chain-shop` has 60 campaign issues in five lanes, one cycle, two outside blockers and one merged pull request. Its second repository, `chain-docs`, has two issues.

### Refusals

The instance refuses to start (exit status 2) when:

- the tmux executable is not a real tmux binary, for example a launcher script that forces a shared team socket;
- the private tmux socket, the server session list or the server `HOME` is not the instance's own;
- `SYNTH_CITY_URL` names another Deck, or a `SYNTH_CITY_*TOKEN*` variable is set;
- the instance `HOME` holds an Agent Mail MCP configuration;
- a harness name, `gh` or `tmux` does not resolve to the instance's fake binary;
- `E2E_ROOT` is not empty and has no `.deck-e2e-root` marker. The instance never deletes such a directory.

`g0/isolation.spec.ts` has one journey for each refusal. It also checks that a process named `tmux attach-session` outside the instance survives the instance start and stop.

### Ports and run identity

`playwright.config.ts` chooses three free ports for each run: `E2E_PORT` and `E2E_SIGNED_IN_PORT` for the instances of the two projects, and `E2E_ISOLATION_PORT` for one more instance, started by `g0/isolation.spec.ts` and by `lane-f/signin.spec.ts` (a sign-in instance with `E2E_SIGNIN=1`). The run has one worker, so the two specs never use the port at the same time; each stops only the process it started. It also makes a random run token, `E2E_RUN_TOKEN`. So several runs on one host do not collide. Set one of these variables to choose a port yourself.

Before the first journey, the guard fixture reads `/health` and refuses to run when the server is not a Deck test instance, or when it reports another run token. A run therefore never tests another agent's instance. The refusal message shows neither the token nor the root. Teardown stops the instances, so the ports are free again.

### The seed clock

`playwright.config.ts` sets `E2E_SEED_NOW` once for each run: the start of the current UTC hour. The seed writes every time as a fixed offset from it. The journeys read the same value through `seedNow()` and `seedAgo()` in `e2e/support/time.ts`. The data is identical in each run, and it stays inside Deck's recent windows, for example the 7-day Audit window.

## Rules for every journey

Import `test` and `expect` from `e2e/support/guard.ts`. The guard fixture runs in every journey. It fails the journey on:

- a console error or an uncaught page error;
- a failed request, or a 4xx or 5xx response that the journey did not declare;
- a request to an origin that is not the instance;
- a repeated request (same method and URL) after a 4xx response.

Declare an expected status before the request: `guard.expectStatus('GET', /\/api\/v1\/work-items\/999999$/, 404)`. A repeat after that 4xx still fails.

The guard has a self-test in `g0/guard.spec.ts`.

Use the helpers:

- `e2e/support/director-key.ts` enters the synthetic Director key: on the sign-in page (`submitKeyOnSignIn`) or, with sign-in off, when Deck asks for it.
- `e2e/support/time.ts` gives the fixed browser zone and locale, the seed clock (`seedNow()`, `seedAgo()`) and local-time assertions (`localClockPattern()`, `localTimeText()`, `expectLocalTime()`).

Use seeded names from `scripts/e2e/scenarios.py`. Do not depend on database IDs that the seed does not fix.

## Run the journeys

From `frontend/`:

```bash
npm run e2e            # all @active journeys; starts and stops the instance
npm run e2e:pending    # all @pending journeys
npx playwright test e2e/g0/routes.spec.ts             # one file
npx playwright test --grep "Overview"                 # journeys whose title matches
npx playwright test --project=signed-in               # one project; both instances start
```

The first run needs the backend venv (`backend/venv`), tmux and Chromium (`npx playwright install chromium`).

Set `E2E_TMUX` when the first `tmux` on `PATH` is a launcher script, for example on a shared agent host: `E2E_TMUX=/usr/bin/tmux npm run e2e`. Set `E2E_NO_TMUX=1` to run with no tmux server at all. The journeys that need live sessions then skip. CI never sets it.

To keep one instance running while you edit a journey:

```bash
# Both terminals: the same port and run token
export E2E_PORT=18785 E2E_RUN_TOKEN=local-run-token-0001
# Terminal 1, from the repository root
E2E_KEEP_ROOT=1 bash scripts/e2e-instance.sh
# Terminal 2, from frontend/
E2E_REUSE_INSTANCE=1 npx playwright test e2e/g0/routes.spec.ts --headed
```

Without the same `E2E_RUN_TOKEN`, the journeys refuse the running instance. For the `signed-in` project, export `E2E_SIGNED_IN_PORT` too, and start the instance with `E2E_PORT=$E2E_SIGNED_IN_PORT E2E_SIGNIN_REQUIRED=1`. Playwright starts an instance that does not run yet.

After a failure, open the trace: `npx playwright show-trace test-results/<journey>/trace.zip`.

### Optional hosted diagnostics

Run **E2E diagnostics** in GitHub Actions on the branch you want to check. Select `pending` for the pending journeys or `flicker-loop` for 20 repetitions of the overview journey. GitHub enables manual dispatch once the workflow is present on the default branch.

The **CI queue times** workflow lists queue wait per required job in its run summary. It starts after the source workflow completes and uses the job timestamps for that run attempt. GitHub activates the completion trigger once the report workflow is present on the default branch.

You can also read a completed run attempt directly from the repository root. For an E2E run, set `REPOSITORY`, `RUN_ID` and `RUN_ATTEMPT` to the GitHub run's repository, ID and attempt number.

```bash
gh api --paginate --slurp "repos/$REPOSITORY/actions/runs/$RUN_ID/attempts/$RUN_ATTEMPT/jobs?per_page=100" \
  | python3 scripts/ci/required_job_queue_times.py E2E
```

## Move a journey from `@pending` to `@active`

The supervisor does this when a lane gate passes:

1. Confirm that the work for the journey is merged into the target branch.
2. Confirm that the `e2e-pending` job shows the journey as passing on that branch.
3. In the journey title, change `@pending` to `@active`.
4. Open a PR with only that change. The required `e2e` job must pass on the PR head.

Do not move a journey to `@active` to make a lane look complete. Do not delete a failing `@active` journey. Fix the cause, or return it to `@pending` with a linked issue.

## Add a lane journey

1. Read the lane issues' "Done when" and the [design reference](../../docs/plans/2026-10-11-v3.1-director-ui/README.md). The issue text is authoritative.
2. Add the seed state that the journey needs to `scripts/e2e/scenarios.py`. Use synthetic data only. Fill every NOT NULL column.
3. Add `e2e/<gate>/<name>.spec.ts` with `@pending` in each title.
4. Run it locally. A pending journey can fail; it must not be flaky.
