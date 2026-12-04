# Synth City mobile · Factory overview and work items

Android-first Flutter prototype. Reads only the factory Overview, work list and individual work items. Use a **disposable controller**. There is no operator key field, sign-in flow, credential storage, or write action. iOS is not configured.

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

Tap the total for all work or a category count for the matching list. In **Work items**, filter by category or team ID (leave the ID blank for all teams). Load the next page when needed. Tap a row to read the controller’s issue, owner and state; Back returns to the same filter and scroll position. A missing item does not discard the list. A `401` on either work read returns to **Sign-in required**, not the previous cached view.

## Verify

From `clients/mobile`:

```sh
flutter analyze
flutter test
# With the disposable instance and reverse mapping above still running:
counts=$(curl -fsS http://127.0.0.1:18765/api/v1/factory/overview | jq -ce .counts)
api=http://127.0.0.1:18765/api/v1/factory
id=$(curl -fsS "$api/work-items?category=attention" | jq -er '.items[0].item.id')
item=$(curl -fsS "$api/work-items/$id" | jq -ce '.work_item | {category,id:.item.id,title:.item.issue_title,issue:.item.issue_number,owner:.owner.name}')
flutter test integration_test/overview_test.dart -d "$EMULATOR" --dart-define="EXPECTED_COUNTS=$counts" --dart-define="EXPECTED_ITEM=$item"
adb -s "$EMULATOR" reverse --remove tcp:18765
```

The integration test compares the rendered counts and item details with independent host reads, then goes Back through the list. The fixture and widget tests exercise the versioned API contract, opaque cursors, navigation races, redirects, refusal before credential transmission, failed refreshes, and sign-in-required responses. The path-scoped mobile workflow is independent of the product gates.
