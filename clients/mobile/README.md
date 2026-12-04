# Synth City mobile · Factory overview, work and teams

Android-first Flutter prototype for read-only factory work, teams and Supervisor status. Use a **disposable controller**. There is no operator key field, sign-in flow, credential storage, or write action. iOS is not configured.

## Run on an Android emulator

Install Flutter **3.38.5**, JDK 17, the Android SDK and an Android emulator. Install the repository's backend and frontend prerequisites before starting the [isolated instance](../../frontend/e2e/README.md#the-isolated-instance).

From the repository root, in a separate terminal:

```sh
E2E_NO_TMUX=1 E2E_PORT=18765 bash scripts/e2e-instance.sh
```

This seeds a temporary SQLite controller with synthetic work, disables dispatch, and binds it to loopback. Stop it with Ctrl+C. If the frontend was already built, use `E2E_SKIP_BUILD=1` to reuse it.

With only the disposable emulator selected (use its ID from `adb devices`):

```sh
cd clients/mobile
flutter pub get
adb -s "$EMULATOR" reverse tcp:18765 tcp:18765
flutter run -d "$EMULATOR"
```

The default address is `http://127.0.0.1:18765`. The reverse mapping lets the app use its own loopback; **do not** expose the controller on your LAN or broaden Android's cleartext policy. Debug HTTP is limited to `127.0.0.1`. For any other host use HTTPS with a trusted certificate. Tap **Change controller** to switch origins for this session. Switching discards the previous observation immediately.

Overview loads once, then **Refresh overview** reads again. Counts and controller observation age are separate from the local time of the last successful read. A failed refresh retains the last observation and labels it stale. With no observation, the app shows unavailable instead of zero. A `401` clears prior data and shows **Sign-in required**, with no further requests to that origin while this screen is in that state. There is no network polling in this milestone.

Tap an Overview count for the matching **Work items** list. Filter by category or pick a team by name; **All teams** clears the team filter. The picker reads the roster, not the teams’ summaries. If a team disappeared after the roster was read, the list says **No team with that ID**. Back from an item preserves the list’s filter and scroll position.

Open **Teams** from the Overview toolbar, then select a team to see its Supervisor. The app reads the selected team’s cached summary, never the protected Supervisor endpoint. Refreshing does not force the controller to recompute the summary. Status and check-in times come from the controller; times are displayed in the device’s local timezone. A missing observation is not the same as an explicit unbound Supervisor. If a refresh fails, the last observation for that team is marked stale, not missed. A `429` pauses requests to that origin until its retry deadline, including manual refreshes. A `401` on any read returns to **Sign-in required**.

## Verify

From `clients/mobile`:

```sh
flutter analyze
flutter test
# With the disposable instance and reverse mapping above still running:
EMULATOR="$EMULATOR" bash tool/test_disposable.sh
adb -s "$EMULATOR" reverse --remove tcp:18765
```

The runner checks that the controller reports a test instance and targets an emulator. Independent host reads provide expected counts, item details, team names and Supervisor observations for the device tests. It uses the repository’s seeded Release crew and Quiet team to exercise both bound and unbound states. Fixture and widget tests cover error paths, timing, authentication and navigation races. The path-scoped mobile workflow is independent of the product gates.
