# Flutter mobile prototype: Android first

**Proposed for Factory Supervisor review.** The first milestone answers two questions on an Android emulator: *What needs attention? How old is this information?* Demonstrate it with real observations from a disposable controller, without asking for a credential.

## Delivery boundary

Build a standalone Flutter project at `clients/mobile/`. Android is the first deliverable. iOS is a credible next target, so keep API models, credential policy, screens and refresh logic in shared Dart. Keep Android build and emulator connection setup outside that code. An Android demonstration does not establish iOS support.

Follow the [roadmap](https://github.com/albiexai/synth-city/pull/1959) and [multi-user design](https://github.com/albiexai/synth-city/pull/1960). The factory owns the backend; the prototype adds no routes. If an observation is missing, show it as unavailable and propose an issue to the Director rather than fetching it via a privileged route.

Use the TUI's [single credential-source model](https://github.com/albiexai/synth-city/pull/1966), not its operator credential. From PR 1, every `FactoryClient` request consults the same `CredentialSource`, including reads that are open today. The prototype source returns no credential. If a source supplies one, the shared transport must reject non-loopback plain HTTP before sending the request. When sign-in arrives, only the source changes, not each screen or route.

Use only a disposable controller for integration. Do not put an operator key on a phone, in the APK, or in build configuration. Provide no key-entry field, credential storage, or request-header/body logging. Use a debug-only loopback connection for the emulator, not a global cleartext exception. Do not follow redirects to a different origin.

## Four implementation PRs

### 1. Overview on an emulator

Add a separate mobile CI workflow with a pinned Flutter SDK version. Run it only on changes matching `clients/mobile/**`; backend-only and web-only PRs must not start a Flutter job. Do not make it a required check or a dependency of any product gate. Leave the existing required checks unchanged.

Implement a typed `FactoryClient` with an injectable transport; its public interface exposes only the permitted reads. Load `GET /api/v1/factory/overview`. Give the screen controller responsibility for loading, refreshing and retaining the last successful observation. A widget rebuild must not start another request.

**Acceptance:** Install the debug app on an Android emulator and display actual counts from the disposable controller. After a successful load, test both a disconnect and a `503` during an upgrade: keep the previous counts and last successful refresh time, marked stale. With no successful load, show “unavailable,” not zero items. A recording transport confirms the default source sends no credential. In a separate test, inject a source returning a synthetic credential and select a plain-HTTP non-loopback origin: the client must refuse and the transport must observe **zero requests**.

**Sign-in boundary (R1):** The prototype targets disposable factories without sign-in configured. A factory with sign-in configured requires authentication even for reads. From PR 1, a `401` on **any read** shows the **“Sign-in required”** screen instead of an unavailable, empty or stale view. Suspend automatic retries and polling for that origin while sign-in is required. Switching controller origins clears the previous origin's observations; sign-in itself remains deferred.

**Transport test:** Load counts successfully from one disposable origin, then switch to a second origin whose read returns `401`. Assert that the screen state is “Sign-in required,” with neither zero counts nor data from the first origin. Advance the refresh clock and verify that the transport received exactly one request to the second origin.

### 2. Work list and item detail

Tapping an Overview count opens the matching team/category filter. Use `GET /api/v1/factory/work-items` and `GET /api/v1/factory/work-items/{item_id}`. Treat pagination cursors as opaque and discard them when filters change. Use controller-provided issue number, title, owner and state where reported; do not derive workflow state on the phone.

**Acceptance:** Page through results, open an item, and go Back without losing the filter or scroll position. Change teams while a page is loading: the old response cannot replace or append to the new list. If the item disappeared, show “no longer available” and keep the list usable.

### 3. Teams and Supervisor observations

Use `GET /api/v1/agent-teams/presets` for the roster. Fetch `GET /api/v1/agent-teams/presets/{preset_id}/summary` only when that team is selected. Use its `supervisor_observation` for the bound actor, status, last check-in, next check due and report when present. Do not issue a second request to the protected Supervisor endpoint.

Never send `force=true` on a summary read, even for pull-to-refresh; use the shared read cache. Render the Supervisor note, actor name and any displayed Mail subjects as plain text, without Markdown, HTML or automatic links.

**Acceptance:** Distinguish an explicit unbound state from a missing observation, and a controller-reported missed check-in from a client refresh failure. Display times locally; do not compute Supervisor health from the phone's clock. Switching teams must never show the previous team's report under the new team name.

### 4. Foreground refresh, accessibility and review

Add pull-to-refresh and periodic polling for the **visible** view. Allow one refresh at a time. On `429`, honor `Retry-After` before the next request, including manual refresh. Stop polling in the background and refresh stale data on resume without bypassing server backoff. Use labels as well as color for health and freshness.

**Acceptance:** Demonstrate a controller change appearing without restarting the app. Exercise background/resume, rotation, large text, TalkBack, disconnect/reconnect and a server refusal. Check that polling does not continue after leaving a screen.

## Verification and review evidence

- Run `flutter analyze` and `flutter test` in `clients/mobile/`. Use the [versioned Factory fixtures](../../backend/tests/factory/fixtures/v1-p04/) for Overview and Work decoding. Cover additive fields, missing optional data, opaque cursors and unsupported responses.
- Use transport and widget tests for request scope, redirects, stale responses after a filter change, navigation, and the difference between stale data, zero items and missing observations. Use the existing [Factory](../api/factory.md) and [Agent Teams](../api/agent-teams.md) API contracts as the references.
- Run Flutter integration tests on an Android emulator against a disposable controller. Give the Supervisor the PR links, results and a short recording: Overview → filtered Work → detail, then Team → Supervisor and a failed refresh. Identify fixture-only coverage and anything not verified on a device.
- After plan approval and merge, submit the four implementation PRs to the Factory Supervisor one at a time, with the evidence for that milestone.

## Explicitly deferred

No sign-in or session storage before [#1962](https://github.com/albiexai/synth-city/issues/1962). No Director actions until users and roles exist ([#1961](https://github.com/albiexai/synth-city/issues/1961)) and clients can gate actions by team ownership ([#1963](https://github.com/albiexai/synth-city/issues/1963)). Terminals, managed Supervisor launch, per-team GitHub identity and factory Supervisor delegation are outside this prototype. It has no v4.6 dependency.
