# Synth City mobile · Factory overview, work, teams and campaigns

Android-first Flutter prototype for read-only factory work, teams, campaign progress and Supervisor status. Use a **disposable controller**. There is no operator key field, sign-in flow, credential storage, or write action. iOS is not configured.

The app follows the phone’s light/dark setting. Its Blue-Hour colours match the controller: orange for actions, teal for healthy or completed work, amber for attention, and a quiet surface for selection. Status text and check marks remain usable without colour. The launcher and splash use the repository’s Synth City mark; text uses system fonts.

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

Only the screen in front refreshes: on opening, then 30 seconds after its previous refresh completes. Pull down or use the labelled refresh control for an earlier read. A dialog, another screen, or putting the app in the background pauses automatic reads. Returning to a screen refreshes it once if it is due; missed intervals do not queue up.

Counts and controller observation age are separate from the local time of the last successful read. A failed refresh retains the last observation and labels it stale. With no observation, the app shows unavailable instead of zero. A `401` clears prior data and shows **Sign-in required**, with no automatic or manual retries while sign-in is required.

Tap an Overview count for the matching **Work items** list. Filter by category or pick a team by name; **All teams** clears the team filter. The picker reads the roster, not the teams’ summaries. If a team disappeared after the roster was read, the list says **No team with that ID**. Back from an item preserves the list’s filter and scroll position.

In the work list or an item’s details, tap **#1234** to open its issue or **PR #1240** to open its pull request. Android opens the link in the GitHub app or browser. Synth City does not fetch GitHub data or pass controller credentials to the other app. An invalid number or repository leaves the number as plain text; an item with no PR has no PR chip. Tap the work title to open its details without leaving Synth City.

Open **Teams** from the Overview toolbar, then select a team to see its Supervisor. The app reads the selected team’s cached summary, never the protected Supervisor endpoint. Refreshing does not force the controller to recompute the summary. Status and check-in times come from the controller; times are displayed in the device’s local timezone. A missing observation is not the same as an explicit unbound Supervisor. If a refresh fails, the last observation for that team is marked stale, not missed.

Open **Campaigns** from the Overview to see live campaigns first. **Load more** continues the list. Each card shows merged issues out of those in scope, any unknown counts, and whether the figures are live or frozen. The snapshot time is local and is separate from the time the phone refreshed. If a count is missing, the card explains why instead of drawing a zero-percent bar. The app reads only the campaign list; it does not fetch GitHub data or request a new snapshot.

A `429` pauses reads across **all** screens for that factory, including manual refresh. The app waits for `Retry-After` (one minute if missing or invalid), up to one hour per refusal. Only the visible screen retries. Other factories have independent waits.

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

If the [controller palette](../../frontend/src/index.css) changes, regenerate the mobile tokens from `clients/mobile` with `dart tool/generate_blue_hour.dart`. Run `flutter test test/blue_hour_test.dart` to check the app’s light and dark roles against the CSS; there is no runtime stylesheet or font download.
