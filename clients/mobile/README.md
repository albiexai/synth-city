# Synth City mobile · Factory overview

Android-first Flutter prototype. The only API request is `GET /api/v1/factory/overview`. Use a **disposable controller**. There is no operator key field, sign-in flow, credential storage, or write action. iOS is not configured.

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

## Verify

From `clients/mobile`:

```sh
flutter analyze
flutter test
# With the disposable instance and reverse mapping above still running:
counts=$(curl -fsS http://127.0.0.1:18765/api/v1/factory/overview | jq -ce .counts)
flutter test integration_test/overview_test.dart -d "$EMULATOR" --dart-define="EXPECTED_COUNTS=$counts"
adb -s "$EMULATOR" reverse --remove tcp:18765
```

The integration test compares the rendered rows with counts read independently on the host. The fixture and widget tests exercise the versioned API contract, redirects, refusal before credential transmission, failed refreshes, and switching to a controller that requires sign-in. The path-scoped mobile workflow is independent of the product gates.
