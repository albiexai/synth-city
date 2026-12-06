# Android app: my factories, remembered and signed in

**Status:** design, 2026-12-06, revised after a builder check and an independent Fable review.

**Director decisions:**
- **Approach A.** Every factory machine runs Tailscale and serves the controller over its Tailscale Serve HTTPS address (`*.ts.net`), so there is no local-network discovery.
- **A read-only phone session** of about 30 days.
- **Dependencies:** Google's code scanner on the phone, and a small QR library on the controller.

## 1. Intent

The Director wants the Android app to be a **status window onto all of his factories**. Each factory is reached over his tailnet.

Today the app talks to one disposable test controller, typed in by address. After this work:
- the app **remembers every factory** it has connected to;
- he **signs in to each one once** (a read-only phone session, valid for about 30 days);
- adding a factory takes **one QR scan** from its Settings page, or typing its HTTPS address.

The app stays read-only, and its session is read-only on the controller too.

## 2. Goals

1. **A Factories list:** each remembered factory with its name, whether it can be reached from this network, whether the phone is signed in, and, when signed in, the two "needs you" counts from the Overview. Tap one to open today's screens for it.
2. **Remember factories across restarts.** Removing one forgets it and signs its session out.
3. **Sign in to each factory** with the v4.5 GitHub device flow, receiving a **read-only phone session**.
4. **Add a factory** by scanning its QR code with the in-app scanner, or by typing its HTTPS address.

## 3. Non-goals and anti-goals

**Non-goals:**
- local or tailnet discovery;
- notifications and background polling;
- write actions;
- iOS;
- a cross-factory dashboard beyond the list's row status;
- GitHub Enterprise sign-in.

**Anti-goals:**
- any credential on the phone other than the per-factory **read-only** session;
- a session that can write, that leaves the phone (in backups), that survives its factory's removal, or that is sent to any origin but the one that issued it;
- the phone signing in to a factory whose full address the Director has not seen and confirmed;
- a factory's name, teams or work shown to anyone who has not signed in;
- plain HTTP except the phone's own loopback (the current rule);
- background polling, or reading all factories at once.

## 4. Constraints

- **The app's existing rules apply** (read-only; existing reads only; colours through the generator), except that the "disposable controller only" rule **ends with M17**. From then on, real factories are allowed, **only signed in with a read-only phone session**. The loopback test controller keeps its anonymous path for the existing `tool/test_disposable*.sh` journeys.
- **HTTPS with a publicly trusted certificate**, in practice `https://<machine>.<tailnet>.ts.net` from Tailscale Serve. User-installed certificate authorities stay untrusted, and `network_security_config.xml` keeps cleartext off.
- **Sign-in prerequisites on the controller:** v4.5 sign-in (S2-a, S2-b1, S2-b2, S2-c1, S2-c2) released, plus this design's controller items C0–C2.
- **Off-tailnet:** when the phone is not on the tailnet, every factory is "not reachable from this network". It is never shown as "down".

## 5. Approaches considered

| | Approach | Outcome |
|---|---|---|
| **A (chosen)** | Remembered list, plus adding by QR code or address | Chosen: every machine runs Tailscale, so `*.ts.net` HTTPS covers all factories. |
| B | A, plus home-network discovery (mDNS) | Dropped: home-network HTTPS can't use a public certificate, and Tailscale covers home machines. |
| C | B, plus discovery through the Tailscale API | Rejected: it needs a Tailscale key on the phone. |

## 6. Controller side (three factory items, after v4.5)

### C0. A read-only phone session

- `POST /auth/github/device/start` accepts `client: "mobile"`.
- **A mobile session:**
  - is **read-only**: the controller refuses it on every method except GET and HEAD, with 403 `read_only_session`, before route authority runs;
  - lasts **30 days**, with an idle limit of **7 days** (both settings);
  - is listed in the user's sessions with `client=mobile`;
  - is revoked by `POST /auth/sign-out` and when the user is removed.
- **It can request terminal tickets for read-only watching only**, never interactive: a mobile session asking for `purpose=interactive` gets 403.
- **Tests:**
  - every write route refuses a mobile session (enumerated from the route table);
  - an interactive ticket is refused;
  - idle and absolute expiry;
  - a removal probe for the read-only guard.

### C1. A stable instance id, confirmed after sign-in

- The controller generates a random `instance_id` (UUID v4) once and keeps it.
- It appears in the public `GET /auth/status` (a hint) and in the authenticated `GET /auth/me` (the confirmation).
- `GET /auth/me` also returns `factory_name`: the configured instance name (`SYNTH_CITY_INSTANCE_NAME`), or null.
- **Tests:** stable across restarts; present with sign-in on and off; `factory_name` only on the authenticated read.

### C2. "Connect a phone": a QR code

- On the Settings page, **admins** see a QR code and the same text, copyable: `synth-city://factory?url=<synth_city_public_url>&id=<instance_id>&v=1`.
- It is shown only when sign-in is on, the device flow is enabled, and the URL is HTTPS. It contains no secret.
- The image is drawn on the server, as SVG, by a small QR library (approved dependency).
- **Tests:** the payload matches the settings; nothing is shown when a condition fails.

## 7. App side

### 7.1 Storage

- **The factory list:**
  - each entry holds `origin` (scheme, host and port: the key), `instance_id` (a hint, confirmed by `/auth/me`), `display_name` (from `/auth/me`, or the host if null), `added_at`, `last_seen_at` and `sign_in_state`;
  - stored in app-private storage.
- **Sessions:**
  - one per origin;
  - encrypted with an Android Keystore AES key that is non-exportable, with `setUnlockedDeviceRequired(true)`;
  - through a small Kotlin platform channel, with no new Dart dependency.
- **Backup:** `android:allowBackup="false"`, plus data-extraction rules, so neither the list nor the sessions leave the phone.
- **Removing a factory:** `POST /auth/sign-out` (best effort), then delete its session and entry.

### 7.2 Adding a factory

1. **Input:**
   - the **in-app scanner** (Google code scanner, through the platform channel; no camera permission; the module may download on first use, and typing stays available);
   - or a **typed** HTTPS address.

   No `synth-city://` intent filter is registered, so links from outside the app are ignored. The payload is parsed strictly: an `https` URL with no credentials, path or query; a UUID; `v=1`. Anything else is refused with the reason.
2. **Confirm the address.** The app shows the full origin (with punycode where it applies) and asks "Add this factory?". Nothing is fetched before confirmation, except `GET /auth/status`.
3. **Read `/auth/status`:**
   - **sign-in off:** "This factory has sign-in off. The app connects only to factories with sign-in." Not added. (Exception: the loopback test controller.)
   - **device flow off:** added, marked "Sign-in from a phone is not enabled".
   - **404 (older than 4.5):** "This factory needs Synth City 4.5 or later." Not added.
4. **Same id, different origin:** the app never moves a session. It shows "This looks like *Name* at a new address <origin>". On yes, it adds the new origin as a separate, signed-out entry and offers to remove the old one.

### 7.3 Sign-in (device flow)

- **Never started automatically.** The Director taps "Sign in" on a confirmed factory.
- **The flow:**
  1. the app calls `POST /auth/github/device/start {client: "mobile"}`, shows the `user_code` and the factory's origin, and offers to open **`https://github.com/login/device`**. That address is fixed in the app; the controller's `verification_uri` is ignored. `MainActivity.openExternal` already allows only `github.com`.
  2. the app polls `/auth/github/device/poll` at the interval given. Its 429 `slow_down` raises the interval. It is **exempt** from the app's general 429 pause.
  3. polling pauses while the browser is in front, and resumes on return. The handle is kept in memory only; after the app is killed, the Director starts again.
- **Then:** the session goes to the Keystore. The app reads `/auth/me` and confirms the `instance_id`. A mismatch with the hint means the session is discarded, and the app shows "This is not the factory the code described".
- **Header:** the session is sent only in `X-Synth-City-User-Session`, and **only to its own origin**: the transport checks the origin on every request, including redirects (redirects are not followed).

### 7.4 The Factories screen

The Factories screen is the first screen when two or more factories are remembered; with one, the app opens it.

```
Factories                         [+] [:]
-------------------------------------------
Home factory                    Signed in
home.<tailnet>.ts.net · seen just now
Needs you 3 · In review 1                 >
-------------------------------------------
Office factory            Sign in needed
office.<tailnet>.ts.net · seen 2 h ago    >
-------------------------------------------
Lab                Not reachable from this
lab.<tailnet>.ts.net        network       >
```

- **Row status:**
  - `GET /health` (public; up or down only);
  - when signed in, the existing `GET /api/v1/factory/overview`, for the counts.
- **Refresh rules:**
  - only while the screen is visible;
  - one factory at a time, with the existing back-off and `Retry-After`;
  - nothing in the background.
- **A 401** on one factory clears only that factory's session, and its row says "Sign in needed".

### 7.5 Inside a factory

- Today's tabs (Overview, Work, Teams, Campaigns, the retrospective) work unchanged, with the session header.
- Terminal watching asks for a **read-only** ticket with the session. A ticket refusal shows "Sign in needed" or "Not allowed", never "offline".
- "Change controller" is replaced by the Factories screen.

## 8. Milestones

| # | Milestone | Depends on |
|---|---|---|
| **C0** | Controller: read-only mobile session (30-day lifetime, 7-day idle limit; GET and HEAD only; read-only tickets only) | v4.5 S2-a, S2-b2, S2-c2 |
| **C1** | Controller: `instance_id` on `/auth/status` and `/auth/me`, plus `factory_name` on `/auth/me` | v4.5 S2-a |
| **C2** | Controller: "Connect a phone" QR on Settings | C1 |
| **M17a** | Android: Keystore session channel, backup rules, a transport with the origin-bound header, POST support | — (can start before v4.5 ships, against test fixtures) |
| **M17b** | Android: device-flow sign-in UI, `/auth/me` check, per-factory 401 handling, read-only terminal tickets; the disposable-controller rule ends | M17a, C0, C1, v4.5 released |
| **M18** | Android: the Factories list, remembered factories, switching, removing (with sign-out), row status | M17b |
| **M19** | Android: add by QR (in-app scanner) or address, with address confirmation, `/auth/status` states and the same-id-new-origin flow | M18, C2 |

The controller items (C0–C2) go into the factory backlog for the release after 4.5. The Android milestones run on the outside agent, reviewed by the Supervisor.

## 9. Left to the builder

- the storage format;
- the layout details within the theme;
- copy;
- back-off timings within the existing rules;
- how the Kotlin channel is split.

## 10. Review record

**Builder check (8 questions), all answered above:**
- session moves on an address change (§7.2 step 4);
- the "unexpected host" check (every add is confirmed, §7.2 step 2);
- home-network certificates (Tailscale `*.ts.net`, §4);
- the name source (C1 `factory_name`);
- sign-in off or device flow off (§7.2 step 3);
- terminals (§7.5, C0);
- missing id (404 means older than 4.5, refused);
- outside links (no intent filter).

**Fable review blockers, all fixed:**
- device-code phishing (confirmation, the fixed GitHub URL, no automatic sign-in, the `/auth/me` identity check);
- a full-role phone token (C0's read-only session);
- an unauthenticated id rewriting addresses (never moved; confirmed by `/auth/me`; keyed by origin).

**Fable review "high" items, all fixed:**
- the mDNS issues, removed with approach A;
- the 24-hour lifetime (C0);
- the leaks (no announcement).

**Medium items, all folded in:**
- the poll's 429 exemption;
- backgrounding;
- the transport header;
- backup;
- per-row reads;
- the code scanner's first-use download.
