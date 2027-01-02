# Synth City mobile · Factory overview, work, teams and campaigns

Android-first Flutter app for factory work, teams, campaign progress and Supervisor status. Real factories require HTTPS and a phone session on Synth City 4.6 or later. A session is read-only unless you allow control at sign-in. There is no operator key field. iOS is not configured.

The app follows the phone’s light/dark setting. Its Blue-Hour colours match the controller: orange for actions, teal for healthy or completed work, amber for attention, and a quiet surface for selection. Status text and check marks remain usable without colour. The launcher and splash use the repository’s Synth City mark; text uses system fonts.

## Add a factory

1. Choose **Factories → Add factory**.
2. Tap **Scan QR code** to scan the code on the factory’s **Installation** page.
   You can also type the HTTPS address and tap **Check address**.
   Include the port if necessary. Omit credentials, paths, query strings and fragments.
3. Check the full address on **Add this factory?**
   The app shows international host names in ASCII (Punycode).
4. Tap **Add** only if you recognize the address.

The Google scanner may download on first use. You can type the address during the download.
The app requests no camera permission. It accepts factory codes only through its scanner.

Before confirmation, the app reads only the public sign-in status from the new address.
It refuses an identity mismatch, a missing status endpoint or a v4.6 factory with sign-in off.
Only the debug loopback controller can use anonymous access.
A v4.7 controller needs sign-in, so it gives no data to it.
If phone sign-in is disabled, the app saves the address and shows **Sign-in from a phone is not enabled**.

If a known factory reports a new address, the app saves a separate signed-out entry.
You can keep the old address or confirm its removal. Sessions never move between addresses.
If the list is full, the app identifies the entry that it will remove before you confirm.
If that entry is the same factory, remove another entry first.

## Sign in

1. Check the address again.
2. Tap **Allow control** or **Read only**.
3. Tap **Copy code and open GitHub**.
4. Paste the code at `https://github.com/login/device`.
5. Return to Synth City to finish.

**Copy code** copies the code only. You can also press and hold the code to copy it.
You can type the code on another device instead.

**Allow control** lets the app type to your Supervisor, start it and stop it.
Starting it can change which Supervisor a team has. Everything else stays read-only.

Control needs Synth City 4.7 or later. An older factory gives a read-only session.
A read-only session on a 4.7 factory shows **Sign in again to control it** on a team’s Supervisor card.
A sign-in from before 4.7 stays read-only until you sign in again.
The phone keeps the old session if you go back or the new sign-in fails.

The app has no chat. To write to your Supervisor from the phone, use [Slack](../../docs/features/supervisor-chat.md).
Chat does not start a stopped Supervisor. You can start it here.

Polling pauses while GitHub is in front. If you close the app, start again.
The app checks the factory identity before saving the session. If the identity differs, check the address with your administrator.

## Install the Android release

The Android package (APK) is a signed installation file. Use the same certificate for updates.

1. Download the APK, its `.apk.sha256` checksum and its `.apk.cert.sha256` certificate fingerprint from the same GitHub release.
2. Select the matching APK name in the commands below.
3. Check the file with SHA-256.
4. Verify the signature with [Android SDK Build Tools](https://developer.android.com/tools/apksigner).

```sh
apk=albiex-synth-city-v4.6.0.apk
sha256sum --check "$apk.sha256"
apksigner verify --print-certs "$apk"
cat "$apk.cert.sha256"
```

5. Compare the signer certificate SHA-256 digest with the fingerprint file and the trusted release notes.
6. Stop if either check fails or the fingerprints differ.
7. Transfer the verified APK to your phone.
8. Open it with the Android package installer.
9. Allow installation from that source only for this installation if Android asks.
10. Remove that permission after installation.

Release builds refuse plain HTTP. Use the factory's HTTPS address. On a Tailscale network, use the full tailnet hostname with a valid certificate for that name.

### Build an unsigned release for testing

Use the repository release version in `VERSION`. Android uses `major * 10000 + minor * 100 + patch`. Minor and patch must each fit two digits. For example, `4.6.0` maps to `4.6.0+40600` in `pubspec.yaml`. Regenerate the brand after a version change.

Run these commands from `clients/mobile` with Flutter 3.38.5, JDK 17 and Android Build Tools 36.0.0.

```sh
flutter pub get --enforce-lockfile
python3 -m unittest discover -s tool -p test_release_apk.py
python3 -I tool/release_apk.py build
```

The build checks both app version labels and the APK manifest against `VERSION`. A mismatch stops the build. The unsigned APK stays local. Do not distribute it.

### Sign and publish the Android release

The Release workflow uses the accepted commit. A dry run skips signing and uploads no APK. The frontend review artifact remains available.

Before publication, the Director sets the repository variable `ANDROID_SIGNING_CERT_SHA256` to the SHA-256 fingerprint of the trusted Android signing certificate.
Use exactly 64 hexadecimal digits without separators or spaces. Uppercase and lowercase letters are valid.
Obtain the fingerprint independently of the APK under review. Do not copy the APK file checksum into this variable.

Only the signing step uses the Director's four signing secrets.

- `ANDROID_KEYSTORE_BASE64` contains the keystore in single-line Base64.
- `ANDROID_KEY_ALIAS` identifies the signing key.
- `ANDROID_STORE_PASSWORD` unlocks the keystore.
- `ANDROID_KEY_PASSWORD` unlocks the signing key.

Missing signing inputs stop publication.
The signing and publication jobs each compare the APK signer's certificate fingerprint with `ANDROID_SIGNING_CERT_SHA256`.
If the variable is missing, malformed or different from the signer fingerprint, the workflow stops publication.
The publication job also verifies the APK signature and checksum before it creates the release.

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

Use **More options → Factories** from any tab. With two or more saved factories the app starts here; with one, it opens that factory directly. With none, enter an address (debug builds open the default loopback controller). Only debug loopback can be used anonymously. The list remembers up to eight addresses, most recent first. Tap a row to open its tabs.

While visible, the list checks one factory at a time. It checks reachability first, then reads **Needs attention** and **In review** from Overview only with that factory’s session. The list waits independently for each factory’s rate limit. A network failure is not a sign-out. A `401` clears only the affected session. The list saves identity, address, sign-in state and timestamps, not work counts.

Each factory has its own session, encrypted using Android Keystore on an unlocked Android 9+ device. Factories and sessions are excluded from backup and transfer. **Remove** asks for confirmation. Removal and replacement of the oldest entry both try to sign out at that address before deleting the local session and entry. If the request fails, local removal still proceeds; the remote session may remain valid until revoked or expired. Switching factories discards the previous factory’s observations. Changing an address never transfers a session.

The bottom bar opens **Overview**, **Work**, **Teams** and **Campaigns**. Switching destinations keeps your place. Android Back returns from detail to its list, then from a root tab to Overview. Only the screen in front refreshes: on opening, then 30 seconds after its previous refresh completes. Pull down for an earlier read, or tap **Refresh** in the Overview toolbar. On narrower layouts, at larger text sizes, and on other tabs, use **More options → Refresh**. A menu, dialog, another screen, or putting the app in the background pauses automatic reads. Returning to a screen refreshes it once if due; missed intervals do not queue up.

**More options → About** shows the app version and the controller version for the selected factory.
When you sign in or restore a session, the app verifies the factory identity from `GET /api/v1/auth/me`.
About and Overview use `controller_version` from that response.
If the field is missing or invalid, About shows **Unknown** and Overview shows no version warning.

The anonymous debug connection reads the public version from `GET /health`.
A v4.7 factory gives no version there.

The app's version check accepts its own minor release and the previous one within the same major version: for example, app 4.6 shows no version warning for controllers 4.5 and 4.6. Signing in with a phone session needs a 4.6 or later controller. Overview explains when to update the controller or the app. A version warning leaves readable data available. An unversioned development build cannot determine the supported range.

Overview leads with the controller’s **observation age**, not the time of the last successful phone read. When stale, it shows both times; long-press a time for its absolute local timestamp, also available to TalkBack. Scheduler state and repository intake eligibility are independent: a running scheduler need not have any eligible repositories. A failed refresh retains the last observation and labels it stale. With no observation, the app shows unavailable instead of zero. A `401` clears prior data. Only an explicit tap starts sign-in.

A `403` shows **Not allowed** and the controller’s reason code when available. It does not mean the factory is offline. Other permitted views remain available.

**Needs you** puts attention and review counts first. **Why it needs you** previews up to three reasons from the current observation: factory reminders on Overview, and actions or blockers on the selected team. Tap a reason to inspect the reported work item or team context. Repository intake totals and reminders without an item ID are context, not links. Incomplete or stale evidence is **unknown**, never an all-clear. No other teams are scanned. The **Needs you** tiles always open factory-wide, all-time lists.

On Overview, **Work** names the campaign when exactly one campaign is active or finishing. The counts and **View all N** cover work items in that campaign. Tap **All time** to see factory-wide counts. Each Work tile opens its category in the displayed scope.

With no live campaign or several live campaigns, Overview explains why it shows all-time counts. If the app cannot verify the campaign or its counts, it shows **Campaign work counts unknown**. You can still select all-time counts.

For an admin, Overview shows **Host**: each host problem or **Host healthy**, the last time away, and the teams that still need a start. The app reads the report at most once a minute. An old, partial or failed report never shows as healthy. Members see no host details and ask for none. A factory older than 4.8 has no report, and the app says so.

For active campaigns, Overview and team detail show **N of M done** from the team summary. Issues **closed without delivery** are reported separately and do not count toward M. An unknown scope is never zero; neither an unknown nor a zero denominator produces a progress bar. Tap an unambiguous Overview campaign card to open that specific campaign’s tracked Work. If the team summary cannot be matched to one campaign, the dashboard does not offer a link based on a guess.

Work defaults to **This campaign** when the selected team has an active campaign. With **All teams**, the same default applies only when there is a single live campaign. Choose **All time** to widen the list. The count names its scope; older controllers that ignore the campaign filter show **all time** without a scope control.

Work cards keep the repository, issue and PR together. The status and waiting reason come before the owner so you can see what is holding an item up. An unfamiliar code is shown underneath an unknown-state label. If no work matches the selected category or team, **Clear filters** returns to all work.

In the work list or an item’s details, tap **#1234** to open its issue or **PR #1240** to open its pull request. Android opens the link in the GitHub app or browser. Synth City does not fetch GitHub data or pass controller credentials to the other app. An invalid number or repository leaves the number as plain text; an item with no PR has no PR chip. Tap the work title to open its details without leaving Synth City.

From **Teams → Team members**, tap a member marked **Watch terminal**. You can also choose **Watch terminal** in an assigned work item’s details to watch its owner. A member without a unique slot ID for the selected team remains visible but cannot be opened. The viewer connects only when exactly one live terminal matches the team and slot, never by display name.

Watching is read-only. All 80 columns fit the phone’s width, even after rotation, and the 24-row grid keeps status bars in place. Scroll vertically for history. Increase the text size to zoom in and pan sideways, then choose **Fit terminal to width** to see every column again. These gestures never resize the agent’s terminal or send input. Leaving the view or backgrounding the app disconnects it; reconnect explicitly for a new grant. The app does not save terminal output or tickets. Android blocks screenshots and Recents previews from the first watch until this app activity is destroyed.

Rotate a live terminal to landscape for full-screen output. The view follows the cursor’s row; scroll for the other rows and the history. While you type in landscape with the keyboard open, the top bar is hidden. Tap the terminal to show or hide its controls. Rotate back to portrait to restore the usual layout, or use Android Back to leave the viewer. If Android’s first full-screen prompt interrupts the stream, dismiss it and tap **Reconnect**.

On your own Supervisor’s terminal, tap **Type**. This needs **Allow control** at sign-in. Use the keys, or write text. **Type** puts the text on the input line. **Type and press Enter** also presses **Enter**. The keyboard’s own key only types. If the text has a character that the controller can drop, the app does not press **Enter** and says so. If another writer takes the pane, or the connection stops, the app returns to watch and drops the unsent text. Leaving the app ends typing. The app does not save typed text, and it asks the keyboard not to learn it.

The Supervisor’s terminal takes the size of its pane from the controller, so typed text stays on the input line. The app scales the pane to the window’s width; increase the text size and pan for a wide pane. A factory that sends no size gives an 80×24 grid. The app never resizes the pane.

With **Allow control**, the team page also offers **Stop Supervisor** and **Restart Supervisor** to its owner. For a stopped Supervisor the button says **Start again**. Both can resume the last conversation or start fresh. If no clear answer comes, the app does not send the request again. It reads the session list and shows what it finds. With a v4.8 factory, the launch form and the restart question show its warning about a critical host problem; you can still go on. A restart waits at most 3 seconds for that warning.

**Teams** shows each team’s description, autonomy, dispatch pause state and configured member count from the roster. Select a team to see its Supervisor. The app reads the selected team’s cached summary, never the protected Supervisor endpoint, and refresh does not force the controller to recompute it. Check-in and due times are relative; long-press for the absolute local time, also available to TalkBack. Status comes from the controller, not the phone’s clock. A missing observation is distinct from an explicitly unbound Supervisor. A failed refresh keeps the last observation with a retry banner; it does not mean the Supervisor missed a check-in.

Choose **Team members** on that team’s detail screen to see each member’s role, harness, model and reasoning effort. Missing names, roles and harnesses show **Unknown**; missing models and reasoning efforts show **Not reported**. The app does not show or save charters, prompts, session identifiers or other launch settings.

Open **Campaigns** to see live campaigns first. Overview and Campaigns show a milestone or label by name with its selector kind beside it; unfamiliar selectors remain plain text. **Load more** continues the list. The status chip describes the campaign; **Counts from a live snapshot** or **Counts from a frozen snapshot** describes its figures. The progress bar shows merged issues out of those in scope. The snapshot time is local and is separate from the time the phone refreshed. If a count is missing, the card explains why instead of drawing a zero-percent bar.

Dates use English month names and local time with the phone’s 12/24-hour setting; localization is a later milestone.

On a **finished** card, choose **View retrospective** to read the stored pace summary and final snapshot measurements. **Not recorded** means the factory has no stored record, not that a read failed. Active and finishing campaigns have no retrospective action. Opening or refreshing a retrospective never requests a snapshot build, a new summary or GitHub data.

A `429` pauses reads across **all** screens for that factory, including manual refresh. The app waits for `Retry-After` (one minute if missing or invalid), up to one hour per refusal. Only the visible screen retries. Other factories have independent waits. The device sign-in poll has its own interval and handles slow-down responses independently.

To exercise the list with a clean, unlocked emulator, start two isolated instances as above, both with `E2E_SIGNIN=1`, one on `E2E_PORT=18765` and the other on `E2E_PORT=18766`. From `clients/mobile`, run `EMULATOR="$EMULATOR" bash tool/test_disposable_signin.sh` (`E2E_PORT` and `E2E_SECOND_PORT` override the host ports). The test approves synthetic accounts using the fixtures’ fake providers, checks both startup paths and counts, switches factories and removes them. It never opens GitHub.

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
