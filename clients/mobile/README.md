# Synth City mobile · Factory overview, work, teams and campaigns

Android-first Flutter app for read-only factory work, teams, campaign progress and Supervisor status. Real factories require HTTPS and a read-only phone session on Synth City 4.6 or later. There is no operator key field or factory write action. iOS is not configured.

The app follows the phone’s light/dark setting. Its Blue-Hour colours match the controller: orange for actions, teal for healthy or completed work, amber for attention, and a quiet surface for selection. Status text and check marks remain usable without colour. The launcher and splash use the repository’s Synth City mark; text uses system fonts.

Choose **Change controller**, check the full HTTPS address and tap **Connect**. Confirm that address again when you tap **Sign in**. Open `https://github.com/login/device` and enter only the code on your phone. Return to Synth City to finish. Polling pauses while GitHub is in front; if you close the app, start again. The app checks the factory identity before saving the session. If the identity differs, check the address with your administrator.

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

The default address is `http://127.0.0.1:18765`. The reverse mapping lets the app use its own loopback; **do not** expose the controller on your LAN or broaden Android's cleartext policy. Debug HTTP is limited to `127.0.0.1`. For any other host use HTTPS with a trusted certificate.

Use **More options → Change controller** to enter an address. Only the debug emulator’s loopback controller can be used anonymously. The app remembers up to eight recent addresses, most recent first. Tap a shortcut, check its full address, then tap **Connect**. Forget a shortcut to remove it. No observations are saved.

Each factory has its own read-only session, encrypted using Android Keystore on an unlocked Android 9+ device. Shortcuts and sessions are excluded from backup and transfer. Forgetting a shortcut or replacing the oldest shortcut removes its associated session first. Changing an address never transfers a session. The app does not follow redirects or save GitHub credentials.

On launch, the app opens the most recent address and verifies any saved session. With no saved factory, use **Change controller** (debug builds open the default loopback address). If the selected controller is unreachable, the app never tries other factories automatically. A `401` clears only that factory’s session. Switching factories discards the previous factory’s observations.

The bottom bar opens **Overview**, **Work**, **Teams** and **Campaigns**. Switching destinations keeps your place. Android Back returns from detail to its list, then from a root tab to Overview. Only the screen in front refreshes: on opening, then 30 seconds after its previous refresh completes. Pull down for an earlier read, or tap **Refresh** in the Overview toolbar. On narrower layouts, at larger text sizes, and on other tabs, use **More options → Refresh**. A menu, dialog, another screen, or putting the app in the background pauses automatic reads. Returning to a screen refreshes it once if due; missed intervals do not queue up. **More options → About** shows the app version and connected controller.

Overview leads with the controller’s **observation age**, not the time of the last successful phone read. When stale, it shows both times; long-press a time for its absolute local timestamp, also available to TalkBack. Scheduler state and repository intake eligibility are independent: a running scheduler need not have any eligible repositories. A failed refresh retains the last observation and labels it stale. With no observation, the app shows unavailable instead of zero. A `401` clears prior data. Only an explicit tap starts sign-in.

A `403` shows **Not allowed** and the controller’s reason code when available. It does not mean the factory is offline. Other permitted views remain available.

**Needs you** puts attention and review counts first. **Why it needs you** previews up to three reasons from the current observation: factory reminders on Overview, and actions or blockers on the selected team. Tap a reason to inspect the reported work item or team context. Repository intake totals and reminders without an item ID are context, not links. Incomplete or stale evidence is **unknown**, never an all-clear. No other teams are scanned. Category tiles and **View all N** still open their factory-wide, all-time lists regardless of earlier Work filters.

For active campaigns, Overview and team detail show **N of M done** from the team summary. Issues **closed without delivery** are reported separately and do not count toward M. An unknown scope is never zero; neither an unknown nor a zero denominator produces a progress bar. Tap an unambiguous Overview campaign card to open that specific campaign’s tracked Work. If the team summary cannot be matched to one campaign, the dashboard does not offer a link based on a guess.

Work defaults to **This campaign** when the selected team has an active campaign. With **All teams**, the same default applies only when there is a single live campaign. Choose **All time** to widen the list. The count names its scope; older controllers that ignore the campaign filter show **all time** without a scope control.

Work cards keep the repository, issue and PR together. The status and waiting reason come before the owner so you can see what is holding an item up. An unfamiliar code is shown underneath an unknown-state label. If no work matches the selected category or team, **Clear filters** returns to all work.

In the work list or an item’s details, tap **#1234** to open its issue or **PR #1240** to open its pull request. Android opens the link in the GitHub app or browser. Synth City does not fetch GitHub data or pass controller credentials to the other app. An invalid number or repository leaves the number as plain text; an item with no PR has no PR chip. Tap the work title to open its details without leaving Synth City.

From **Teams → Team members**, tap a member marked **Watch terminal**. You can also choose **Watch terminal** in an assigned work item’s details to watch its owner. A member without a unique slot ID for the selected team remains visible but cannot be opened. The viewer connects only when exactly one live terminal matches the team and slot, never by display name.

Watching is read-only. All 80 columns fit the phone’s width, even after rotation, and the 24-row grid keeps status bars in place. Scroll vertically for history. Increase the text size to zoom in and pan sideways, then choose **Fit terminal to width** to see every column again. These gestures never resize the agent’s terminal or send input. Leaving the view or backgrounding the app disconnects it; reconnect explicitly for a new grant. The app does not save terminal output or tickets. Android blocks screenshots and Recents previews from the first watch until this app activity is destroyed.

Rotate a live terminal to landscape for full-screen output. Tap the terminal to show or hide its controls. Rotate back to portrait to restore the usual layout, or use Android Back to leave the viewer. If Android’s first full-screen prompt interrupts the stream, dismiss it and tap **Reconnect**.

**Teams** shows each team’s description, autonomy, dispatch pause state and configured member count from the roster. Select a team to see its Supervisor. The app reads the selected team’s cached summary, never the protected Supervisor endpoint, and refresh does not force the controller to recompute it. Check-in and due times are relative; long-press for the absolute local time, also available to TalkBack. Status comes from the controller, not the phone’s clock. A missing observation is distinct from an explicitly unbound Supervisor. A failed refresh keeps the last observation with a retry banner; it does not mean the Supervisor missed a check-in.

Choose **Team members** on that team’s detail screen to see each member’s role, harness, model and reasoning effort. Missing names, roles and harnesses show **Unknown**; missing models and reasoning efforts show **Not reported**. The app does not show or save charters, prompts, session identifiers or other launch settings.

Open **Campaigns** to see live campaigns first. Overview and Campaigns show a milestone or label by name with its selector kind beside it; unfamiliar selectors remain plain text. **Load more** continues the list. The status chip describes the campaign; **Counts from a live snapshot** or **Counts from a frozen snapshot** describes its figures. The progress bar shows merged issues out of those in scope. The snapshot time is local and is separate from the time the phone refreshed. If a count is missing, the card explains why instead of drawing a zero-percent bar.

Dates use English month names and local time with the phone’s 12/24-hour setting; localization is a later milestone.

On a **finished** card, choose **View retrospective** to read the stored pace summary and final snapshot measurements. **Not recorded** means the factory has no stored record, not that a read failed. Active and finishing campaigns have no retrospective action. Opening or refreshing a retrospective never requests a snapshot build, a new summary or GitHub data.

A `429` pauses reads across **all** screens for that factory, including manual refresh. The app waits for `Retry-After` (one minute if missing or invalid), up to one hour per refusal. Only the visible screen retries. Other factories have independent waits. The device sign-in poll has its own interval and handles slow-down responses independently.

To exercise sign-in on an unlocked, clean emulator, start the isolated instance above with `E2E_SIGNIN=1`. From `clients/mobile`, run `EMULATOR="$EMULATOR" bash tool/test_disposable_signin.sh`. The test driver approves a synthetic account with the instance’s fake provider, verifies Overview after a restart, and forgets the session. It never opens GitHub.

## Verify

From `clients/mobile`:

```sh
flutter analyze
flutter test
# Only on a disposable Android 9+ emulator, unlocked:
flutter test integration_test/session_store_test.dart -d "$EMULATOR"
# With the disposable instance and reverse mapping above still running:
EMULATOR="$EMULATOR" bash tool/test_disposable.sh
# For the terminal test, start e2e-instance.sh with its private tmux enabled.
# E2E_ROOT must match that instance's local directory.
EMULATOR="$EMULATOR" E2E_ROOT="$E2E_ROOT" bash tool/test_disposable_terminal.sh
adb -s "$EMULATOR" reverse --remove tcp:18765
```

The campaign-scope journey needs a separate fixture with an active campaign. From `clients/mobile/`, create a private directory with `export E2E_ROOT=$(mktemp -d /tmp/mobile-campaign.XXXXXXXX)` and run `bash tool/test_disposable_campaign.sh --serve`. In another terminal, with the same `E2E_ROOT` and the disposable emulator’s `EMULATOR` serial, run `bash tool/test_disposable_campaign.sh`. It compares the app with anonymous controller reads, including an issue closed without delivery and an in-scope issue with no tracked Work row. Stop the fixture with Ctrl+C.

The runner checks that the controller reports a test instance and targets an emulator. Independent host reads provide expected counts, item details, team names and Supervisor observations for the device tests. It uses the repository’s seeded Release crew and Quiet team to exercise both bound and unbound states. Fixture and widget tests cover error paths, timing, authentication and navigation races. The path-scoped mobile workflow is independent of the product gates.

If the [controller palette](../../frontend/src/index.css) changes, regenerate the mobile tokens from `clients/mobile` with `dart tool/generate_blue_hour.dart`. Run `flutter test test/blue_hour_test.dart` to check the app’s light and dark roles against the CSS; there is no runtime stylesheet or font download.

The Android launcher, launch screen and Overview use the lit skyline from the controller header. About uses its light and dark wordmarks. If `frontend/public/albiex-logo-compact*.svg`, the launcher ground or `pubspec.yaml`’s version changes, run `bash tool/generate_brand.sh` from `clients/mobile` with JDK 17 and the Android SDK command-line tools installed. `flutter test test/brand_test.dart` checks the bundled artwork and displayed version against their sources.
