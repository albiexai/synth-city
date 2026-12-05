# Multi-user step 2: GitHub sign-in (v4.5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In Synth City each task is **one v4.5 campaign work item and one PR under 1,500 changed lines**, labelled `security` (V2 reviews, then V1, who removes the hold).

**Goal:** People sign in to a factory with GitHub, in the browser and through the device flow, and only admitted logins get in. Once sign-in is configured, nothing is readable anonymously except liveness. The operator key stays as the audited emergency key. A factory without sign-in configured behaves exactly as after step 1.

**Architecture:**
- Step 1's resolver (`app/services/principal.py`) gains a second source, **user sessions**: opaque tokens sent in the `X-Synth-City-User-Session` header and stored only as hashes.
- Two GitHub flows, the **web flow** (authorization code with PKCE, a single-use `state`, the code posted back by the web UI) and the **device flow** (the controller polls GitHub; the client polls the controller with an opaque handle), end in the same function. It reads the GitHub user once, checks admission, creates a session and **discards the GitHub token**.
- Admission covers the users with a bound GitHub identity, plus pending **invitations** (logins only).
- One read dependency enforces "reads need sign-in" when sign-in is on. A route-enumeration test keeps new routes from staying open.

**Tech Stack:** FastAPI, async SQLAlchemy, `httpx` (already a dependency; no new dependency), pytest with an `httpx.MockTransport` fake of GitHub; React 19 + TypeScript + Vitest + Playwright.

**Spec:**
- `docs/superpowers/specs/2026-12-04-multi-user-factory-design.md`: "Users and roles", "Sessions", decisions 1, 3, 6 and 7, and step 2.
- `docs/superpowers/specs/2026-12-05-v45-campaign-design.md` §6, §7, §10 and §11 (these win).
- The step 1 plan, `docs/superpowers/plans/2026-12-04-multi-user-step1-users-roles.md`, defines `Principal`, `PRINCIPAL_SOURCES`, `FactoryUser`, `TeamDirector`, `ROUTE_AUTHORITY` and `require_route_authority`.

## Global Constraints

- **Sign-in is on** only when `github_oauth_client_id`, `github_oauth_client_secret` **and** `operator_token` are all non-empty (`signin_enabled()`).
  - If the OAuth settings are set without an operator key, the server starts with sign-in **off** and logs one warning that names the missing setting. Installation health (IH-5b) fails with that reason.
  - Settings are read at **call** time, never captured at import (the `require_operator` docstring explains why).
- **With sign-in off, every route answers exactly as after step 1.** Step 1's `test_single_user_unchanged.py` literals and the S1-a2 probe pass unchanged. The `/auth/*` routes answer 404 `signin_not_configured`.
- **Credentials:**
  - The OAuth client secret lives in `backend/.env` and never in an exported environment.
  - A session token is shown to its client exactly once, and stored as `sha256` only.
  - The GitHub access token obtained during sign-in is used for the single `GET /user` call and then dropped. It is never stored, logged, returned or put in an audit row.
  - Tests assert the absence of every token and of the client secret in responses, the database and `caplog`.
- **No cookies.** Every client sends the session in a header (design decision 7), so CSRF protection is not needed. The web UI keeps the token in `sessionStorage`, as it keeps the operator key today.
- **The Mail-session rule is unchanged:** a request carrying an agent's Mail session never gains user authority. A user session sent **together with** a Mail session is refused with 403 `director_action_not_via_mail` on user-authority routes, as for the key.
- **Identity is the GitHub numeric user id,** bound at first sign-in. The login is display data that can change. A login that a different GitHub account later takes over does **not** inherit the user.
- **Faked GitHub in tests.** No test reaches github.com. Endpoints come from `github_oauth_base_url` (default `https://github.com`) and the existing GitHub API base URL setting.
- `/health` with sign-in on answers `{"status": "ok"|"degraded"}` only (decision 6). Everything else in `/health` moves to the authenticated `GET /api/v1/health`.
- **Real GitHub testing** happens only on the isolated instance, against the Director's test OAuth App. Its credentials reach that instance's `backend/.env` only.

## Revision 2026-12-05 (after a builder check and an independent Fable review). This section wins over the task text below.

**R1. When sign-in is on.** `signin_enabled()` requires all of the following to be non-empty or true:
- `github_oauth_client_id`
- `github_oauth_client_secret`
- `operator_token`
- `synth_city_public_url`
- `mail_capability_tokens_required`

Otherwise sign-in stays **off**, and one start-up warning names each missing setting. IH-5b checks the same list.

Without capability tokens, `mail_session` accepts a request with no header, so `agent` and `open` writes would stay anonymous.

Test `test_open_and_agent_writes_refuse_anonymous_with_signin_on` walks every `open` and `agent` write with no credential and sign-in on, and asserts no 2xx. Explicitly listed public routes are excepted: the sign-in starts and the MCP OAuth callback. `agent_or_user` never accepts a `None` session.

**R2. Identity is pinned when a user is added, not at sign-in.** This replaces Task 2's admission rules 2–4.
- There is no invitations table. S1-d's `POST /users {github_login, role}` resolves the login to its numeric id **at add time**, through GitHub's `GET /users/{login}` using the factory's GitHub client. It stores both values. An unknown login is a 404, `github_login_not_found`.
- **Admission is one rule:** a non-removed user whose `github_user_id` equals the id GitHub returns. Otherwise the answer is 403 `not_admitted`.
- On every sign-in, `github_login` is refreshed from GitHub. A renamed login therefore never blocks adding whoever takes the old name.
- **Logins are compared in lower case.** The unique index becomes `lower(github_login)` among non-removed users.
- **Re-adding a removed user** whose id matches **revives** that row with the new role and clears `removed_at`. It is never a second row, and never a 500.
- **Bootstrap claim:** `POST /users/bootstrap/claim {github_login}`, emergency key only. It resolves and pins the id the same way, and returns `{github_login, github_user_id, avatar_url}` so the Director can see whose account it is.
- **Undoing the claim:** `DELETE /users/bootstrap/claim`, emergency key only. It clears the login and id and revokes the bootstrap user's sessions.
- Tests:
  - `test_add_user_pins_numeric_id`
  - `test_login_renamed_and_taken_over_not_admitted` (the same login, a different id)
  - `test_signin_refreshes_login`
  - `test_readd_removed_user_revives_row`
  - `test_bootstrap_unclaim_revokes_sessions`
  - `test_login_case_insensitive_unique`

**R3. The web flow keeps no server-side state** (this fixes the anonymous lock-out and login CSRF).
- The **browser** generates the PKCE verifier and a random `nonce`, keeps both in `sessionStorage`, and sends the S256 challenge to `POST /auth/github/web/start`.
- The server returns the authorize URL with a **signed state**: `state = base64url(nonce|challenge|expires) + HMAC-SHA256`. The key is a random 32-byte secret generated at start in process memory. A restart only invalidates logins in progress.
- `AuthCallbackPage` refuses a callback whose `state` does not carry the stored `nonce` (Vitest: `test_callback_rejects_foreign_state`). Then it posts `{code, state, code_verifier}`.
- The server verifies the HMAC, the expiry, and that `S256(code_verifier) == challenge`, before calling GitHub. Single use comes from GitHub, which accepts a code only once.
- `SigninAttempt` is used **only** by the device flow.
- The callback page is served by the frontend. When the backend serves `frontend/dist`, the uvicorn access log for `/auth/callback` is written without its query string: add a log filter and the test `test_callback_query_not_logged`.

**R4. Device flow.**
- It is enabled separately by `github_device_flow_enabled: bool = False`, and needs "Enable Device Flow" ticked on the OAuth App. IH-5b reports GitHub's `device_flow_disabled` reply as a fail with that fix.
- Device sessions last **24 h** at most.
- `SigninAttempt` gains `last_polled_at` and an updatable `interval_seconds`. GitHub's `slow_down` raises the interval.
- Starts are limited **per client address** (an in-memory token bucket: 5 a minute, 30 an hour) and to **200** unconsumed attempts factory-wide. Refusals before GitHub is called are **not** audited.
- Device sign-ins are audited with `client=device`, and shown in the user's session list.

**R5. GitHub replies.**
- Token-endpoint errors come back as HTTP 200 with an `error` field. `bad_verification_code`, `incorrect_client_credentials`, `redirect_uri_mismatch` and `unsupported_grant_type` map to 400 `github_code_invalid` or 503 `signin_misconfigured`, with the GitHub error name **only** in the audit row.
- Network failures and 5xx replies become 502 `github_unavailable`.
- PKCE support is verified on the isolated instance with the test App before S2-b1 merges. If GitHub rejects S256, the verifier stays in the browser and the challenge is dropped. That is recorded in the PR and needs a security review.

**R6. Audit identity.**
- Session writes keep `actor_kind="operator"`, because three services use `actor_kind != "operator"` to mean "not a human Director action": `campaign_finish_service.py:38`, `campaign_design_review_service.py:570,602` and `campaign_snapshot_service.py:3056`.
- They set `actor_user_id`, as step 1 R5 does.
- S2-a adds `FactoryAuditEvent.actor_credential: "emergency_key" | "session" | None`. This is additive, and step 1's literals check only `actor_kind` and `via`.
- A session sent together with a Mail session is refused and audited with that user's id.
- A session sent together with a **wrong** key header is 401 `operator_token_invalid`. A present key header is always checked, never ignored.

**R7. The read gate.**
- `require_read_authority` is attached **once** at the app, on the `/api` prefix, in `main.py`, plus `/health`. It is not attached per router, because `GET /api/v1/health` is defined on the aggregate router.
- `READ_AUTHORITY` is enumerated from the **real app's** routes.
- Each GET belongs to exactly one table. GETs already in `ROUTE_AUTHORITY` (ticket routes, campaign previews) are excluded from `READ_AUTHORITY`, and a test asserts the two tables do not overlap.
- New classes:
  - `ticket`: reads authorised only by `X-Synth-City-Terminal-Token`, such as cc-bridge attachments;
  - `public`: `GET /api/v1/mcp/auth/callback`, a browser redirect with no header.
- `/docs`, `/redoc` and `/openapi.json` are `user` when sign-in is on.
- `/api/v1/health` and `/api/v1/health/findings` are `user`.
- The dependency opens a database session **lazily**, only when a session header must be resolved. Routes without a database dependency keep none when sign-in is off.
- `last_used_at` is written at most once every **5 minutes**.
- `/health` with sign-in on returns `{"status": <today's value, e.g. "running">}`. When `test_instance` is set, it keeps the test-instance identity block, which `frontend/e2e/support/instance-identity.ts` and `scripts/isolated-runtime-kit.sh` read.

**R8. Agent and Supervisor reads (S2-c2).**
- `agent_or_user` accepts a current Mail session **or** an external-actor Bearer credential.
- The Mail shim (`mcp_shim/agent_mail_server.py`) sends the actor Bearer on its 17 GET paths when it holds one, as it already does on `/external/agent-mail/*`. The list is in the PR.
- `scripts/supervisor/checkin.py` and `scripts/attempt-recovery-preflight.sh` send the operator key on reads when it is configured.
- Test `test_supervisor_shim_reads_with_actor_credential`.

**R9. The web client (S2-d).**
- One shared header helper is used by every request. The 8–11 raw `fetch` sites, such as `MarketplaceBrowser.tsx:81`, `cc-bridge/api.ts:31` and `actorAuth.ts`, move to it.
- At sign-in, a stored emergency key is **cleared**.
- The backup download becomes a `fetch` with the header and a blob, not a plain link.
- A new tab opened with `window.open` signs in again. This is accepted and documented, because `sessionStorage` is per tab.

**R10. Clients on a factory with sign-in on** (Supervisor's call, within design decisions 6 and 7; the Director checks it):
- 4.5 releases with sign-in **off** on the live factory, so no current client breaks at release.
- On a factory with sign-in on:
  - The **TUI** needs the device flow. That is the outside TUI agent's step 3 work, and until then it reads with the emergency key.
  - The **Android app** does not work until its own sign-in milestone. It never holds the key.
- The user guide states both.

**R12. Amendments from the step 3 (web) plan review.**
- **S2-a** adds the anonymous `GET /auth/status` → `{signin_enabled, device_flow_enabled}`, always 200 and classified `public`.
- **S2-a** defines `GET /auth/me` as `{user_id, github_login, display_name, role, credential, directed_preset_ids, github_avatar_url}`; S3-b1 fills in `directed_preset_ids`.
- **S2-b1:** `GET /users` returns `github_user_id`, `github_avatar_url` and `removed_at`, and `POST /users` returns the created user.
- **S2-c1** classifies these reads as `user`: a team's audit events, scope limits, work-item revisions and `GET /users`. Design decision 6: everyone signed in sees every team.

**R13. Mockup review (Director-approved, 2026-12-05).**
- **`github_identity_mismatch` is gone** (R2 superseded it). The only admission refusal is `not_admitted`. In Task 4 and Review Focus 1, read `test_login_renamed_and_taken_over_not_admitted`.
- **Preview before saving, owned by S2-b1:** `GET /users/github/{login}` (admin, or the emergency key) returns `{github_user_id, login, name, avatar_url, created_at}` without saving. Both `POST /users` and `POST /users/bootstrap/claim` take the previewed `github_user_id` and refuse 409 `github_identity_changed` when the login now resolves to another id. This replaces the step 3 plan's R8 route. Tests:
  - `test_add_user_refuses_changed_identity`;
  - `test_claim_refuses_changed_identity`.
- **`factory_users.last_signed_in_at`** is set in `complete_signin` (S2-b1); key use does not set it. `GET /users` returns it **to admins only** (null for members). Tests:
  - `test_last_signin_hidden_from_members`;
  - `test_key_use_does_not_set_last_signin`.
- **"Sign in with a different account":** `POST /auth/github/web/start {select_account: true}` adds `prompt=select_account` to the authorize URL.
- **Naming:** `/auth/status` and the sign-in page name the product only, never the factory.
- **Mockups** (binding for layout and copy; the plan wins on a conflict):

| Item | Mockups |
|---|---|
| S2-d | `sign-in.html`, `sign-in-phone.html`, `sign-in-states.html`, `header-states.html` |

**R11. Dependencies.** Every user-authority route is resolved by step 1's resolver after S1-c2. Ticket principals and `actor_user_id` arrive in S1-e. S2-a therefore needs S1-e, and S1-d's user removal calls `revoke_user_sessions`, which S2-a adds.

## Review Focus

1. **A login renamed and taken over by another GitHub account.** A sign-in with a matching login but a different `github_user_id` is refused with `github_identity_mismatch`. (S2-b `test_login_takeover_refused`.)
2. **A replayed or cross-flow `state` or device handle.** The second use is refused, and so is a web `state` used on the device poll. (S2-b `test_state_single_use`, `test_device_handle_cannot_complete_web_flow`.)
3. **A removed user with a live session.** The session stops resolving immediately, on every route and ticket. (S2-a `test_removed_user_session_refused_everywhere`.)
4. **A new read route added after this step.** The enumeration test fails until the route is classified. (S2-c `test_every_read_route_classified`.)
5. **The operator key used while sign-in is on.** It still works for every route, and it is audited as `emergency_key`. (S2-c `test_emergency_key_reads_and_writes_with_signin_on`.)

---

### Task 1 (S2-a): User sessions as a principal source

**Ready:** after S1-b.

**Files:**
- Modify:
  - `backend/app/models/database.py`: add `UserSession`, and on `FactoryUser` add `github_user_id: int | None` (unique) and `github_avatar_url: str | None`;
  - `backend/app/database.py`: both migration paths;
  - `backend/app/services/principal.py`: add `user_session_source` to `PRINCIPAL_SOURCES` after the operator key;
  - `backend/app/config.py`: add `user_session_idle_minutes: int = 720` and `user_session_max_hours: int = 168`;
  - `backend/app/api/v1/deps.py`: `operator_write_context` and the audit `via` also cover a user session.
- Create: `backend/app/services/user_sessions.py`; `backend/app/api/v1/auth_sessions.py` (`GET /auth/me`, `POST /auth/sign-out`, `GET /auth/sessions` for one's own, `DELETE /auth/sessions/{id}` for one's own, or any as an admin).
- Test: `backend/tests/users/test_user_sessions.py`

**Interfaces:**
```python
class UserSession(Base):      # __tablename__ = "user_sessions"
    id: int; user_id: int  FK factory_users.id ON DELETE CASCADE
    token_sha256: str (unique, 64 hex); client: str  # "browser" | "device"
    created_at: datetime; last_used_at: datetime; expires_at: datetime; revoked_at: datetime | None
    user_agent: str | None    # truncated to 200 characters, display only
async def create_session(db, user_id: int, client: str, user_agent: str | None) -> str   # returns the token once; secrets.token_urlsafe(32)
async def resolve_session(db, token: str, now: datetime) -> FactoryUser | None
    # None if: unknown hash, revoked, past expires_at, idle > user_session_idle_minutes, user removed
    # Updates last_used_at at most once a minute.
async def revoke_user_sessions(db, user_id: int, reason: str) -> int
async def user_session_source(request, db) -> Principal | None
    # Reads X-Synth-City-User-Session. Returns None when the header is absent.
    # Present but invalid → HTTPException(401, "user_session_invalid"); never falls through to anonymous.
# Principal.credential gains "session"; Principal.session_id: int | None
def signin_enabled() -> bool
```
- `user_session_source` returns `None` whenever `signin_enabled()` is false, so a stray header has no effect on a factory without sign-in.
- The operator key wins when both a key and a session are sent; the audit records `emergency_key`.
- Step 1 S1-d's user removal calls `revoke_user_sessions` (one line added there if S1-d has merged; otherwise S1-d's builder adds it, and this task adds `test_removed_user_session_refused_everywhere` either way).

- [ ] **Step 1: Write the failing tests:**
  - `test_session_token_stored_hashed_only` (the database holds no token text);
  - `test_session_resolves_to_user_principal` (`credential == "session"`);
  - `test_expired_idle_revoked_sessions_refused`;
  - `test_invalid_session_header_is_401_not_anonymous`;
  - `test_session_header_ignored_when_signin_off`: the step 1 literals are unchanged;
  - `test_removed_user_session_refused_everywhere`: a write route, a read with sign-in on, and a ticket route;
  - `test_session_with_mail_session_refused_on_user_route`;
  - `test_key_and_session_together_audited_as_emergency_key`;
  - `test_member_cannot_revoke_others_sessions`;
  - `test_no_token_in_caplog`;
  - a removal probe per new guard.
- [ ] **Step 2: Run** `cd backend && pytest tests/users/test_user_sessions.py -v` → FAIL. **Step 3: Implement.** **Step 4: Run** it with `tests/users` → PASS.
- [ ] **Step 5: Commit** `feat(users): user sessions as a principal source (#1962)`.

### Task 2 (S2-b): GitHub web and device flows, admission and the bootstrap claim

**Ready:** after S2-a and S1-d (the users API it extends).

**Files:**
- Modify:
  - `backend/app/config.py`: add `github_oauth_client_id: str = ""`, `github_oauth_client_secret: str = Field(default="", repr=False)`, `github_oauth_base_url: str = "https://github.com"` and `synth_city_public_url: str = ""` (the web UI's origin, which builds the redirect URI);
  - `backend/app/api/v1/users.py`: invitations, and the bootstrap claim;
  - `backend/app/api/v1/route_authority.py`: entries for every new route;
  - `backend/app/main.py`: log the sign-in state at start.
- Create:
  - `backend/app/services/github_signin.py`;
  - `backend/app/api/v1/auth_github.py`;
  - `UserInvitation` and `SigninAttempt` models in `backend/app/models/database.py`, created in both migration paths.
- Test: `backend/tests/users/test_github_signin.py`, `test_invitations.py`

**Interfaces:**
```python
class SigninAttempt(Base):      # "signin_attempts": short-lived and single-use
    id: int; handle_sha256: str (unique); flow: str  # "web" | "device"
    code_verifier: str | None   # web (PKCE S256)
    device_code: str | None     # device; never returned to the client
    interval_seconds: int | None; created_at; expires_at; consumed_at: datetime | None
class UserInvitation(Base):     # "user_invitations"
    github_login_lower: str (PK); role: str; invited_by_user_id: int; created_at
# Routes (all 404 signin_not_configured when signin is off; all anonymous except as noted):
POST /auth/github/web/start      -> {authorize_url, state}       # state = the handle; 10 min TTL
POST /auth/github/web/complete   {code, state} -> {session_token, user}
POST /auth/github/device/start   -> {user_code, verification_uri, handle, interval, expires_in}
POST /auth/github/device/poll    {handle} -> 202 {status: "pending"|"slow_down"} | 200 {session_token, user}
POST /users/invitations          {github_login, role}   # admin
DELETE /users/invitations/{login}                       # admin
POST /users/bootstrap/claim      {github_login}         # emergency key only (Principal.credential == "emergency_key")
async def complete_signin(db, github_access_token: str, client: str, ua: str | None) -> tuple[str, FactoryUser]
```
- **Admission**, in `complete_signin` after `GET /user` returns `id` and `login`:
  1. A non-removed user with `github_user_id == id` → that user.
  2. Else a non-removed user with `github_login` equal to the login (case-insensitive) and `github_user_id IS NULL` → bind the id. This covers the bootstrap claim and users added by login.
  3. Else a user with that login but a **different** `github_user_id` → 403 `github_identity_mismatch`.
  4. Else a pending invitation for the login → create the user with the invitation's role, bind the id, delete the invitation.
  5. Else → 403 `not_admitted`. Nothing is stored about the unknown account.
- **The bootstrap claim** sets `github_login` on the bootstrap user, which must still have no bound id. Then the first sign-in binds the id by rule 2. It cannot rename another user, and it is refused once bound (`bootstrap_already_claimed`).
- **Web flow:** the authorize URL uses scope `""` (public profile), `redirect_uri = {synth_city_public_url}/auth/callback`, `state` and PKCE `code_challenge`. `complete` exchanges the code with the client secret and the verifier at `{github_oauth_base_url}/login/oauth/access_token`. It fails closed on any GitHub error with 502 `github_unavailable` and no detail text.
- **Device flow:**
  - `poll` refuses a call that comes sooner than `interval_seconds` after the previous one (429 `slow_down`), and passes GitHub's `slow_down`, `authorization_pending`, `expired_token` and `access_denied` through as statuses.
  - At most **20** unconsumed attempts per flow at once (429 `too_many_signin_attempts`); expired rows are swept at every start.
- Every successful sign-in and every refusal writes a `FactoryAuditEvent`: actor `user` with the user id, or `anonymous` with the code, but **never** the token or code.

- [ ] **Step 1: Write the failing tests** (GitHub faked with `httpx.MockTransport`):
  - `test_web_flow_signs_in_invited_login_and_consumes_invitation`;
  - `test_state_single_use`;
  - `test_state_expired`;
  - `test_pkce_verifier_sent_on_exchange`;
  - `test_device_flow_pending_then_success`;
  - `test_device_poll_too_fast_is_slow_down`;
  - `test_device_handle_cannot_complete_web_flow`;
  - `test_unknown_login_not_admitted_and_nothing_stored`;
  - `test_login_takeover_refused`;
  - `test_bootstrap_claim_then_signin_binds_bootstrap_admin` (role admin, Director of every team);
  - `test_bootstrap_claim_requires_emergency_key` (a session-signed admin gets 403);
  - `test_github_error_is_502_without_detail`;
  - `test_access_token_never_stored_or_logged` (the database dump, the response and `caplog`);
  - `test_routes_404_when_signin_off`;
  - `test_signin_settings_without_operator_key_stay_off`;
  - a removal probe per guard.
- [ ] **Step 2: Run** `pytest tests/users/test_github_signin.py tests/users/test_invitations.py -v` → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(users): GitHub sign-in, web and device flows, invitations (#1962)`.

### Task 3 (S2-c): Reads behind sign-in, `/health`, and tickets for signed-in users

**Ready:** after S2-a and S1-c2. Before it starts, IH-3 has merged, because both change `/health`; the later one rebases.

**Files:**
- Create:
  - `backend/app/api/v1/read_authority.py`:
    ```python
    READ_AUTHORITY: dict[tuple[str, str], Literal["public", "user", "admin", "agent_or_user"]]
    async def require_read_authority(request: Request, db: AsyncSession = Depends(get_db)) -> None
    ```
    - It is attached once per router in `router.py`, alongside step 1's `require_route_authority`, for methods `GET` and `HEAD`.
    - With sign-in **off**, it returns at once.
    - With sign-in **on**:
      - `public` → pass;
      - `user` → a session or the emergency key, else 401 `signin_required`;
      - `admin` → an admin principal, else 403 `admin_required`;
      - `agent_or_user` → also accepts a current Mail session or an external-actor credential, the existing agent read paths.
  - `backend/tests/users/test_read_authority.py`.
- Modify:
  - `backend/app/main.py` `/health`: with sign-in on, it returns only `status`;
  - `backend/app/api/v1/deps.py` `factory_read_visibility`: a `("user", user_id, role)` branch, where an admin maps to `"operator"` visibility;
  - `backend/app/api/v1/agent_bridge/router.py` and `cc_bridge/router.py` `get_terminal_token`: with sign-in on, **every** purpose needs a principal (read-only and attachment tickets included). Interactive keeps S1-e's rules. The agent Mail shim's own session credential is still accepted for its tickets.
- Test: `test_read_authority.py`; extend `backend/tests/test_test_instance.py` only by adding new cases.

**Interfaces:**
- `READ_AUTHORITY` keys are built like `ROUTE_AUTHORITY`'s, over every `GET`/`HEAD` `APIRoute` in every module, including `agent_bridge` and `cc_bridge`.
- `public`: `/health`, the `/auth/github/*` starts, and static frontend assets (outside `/api`).
- `admin`: every read that is on `require_operator` or `require_operator_for_file_access` today.
- `agent_or_user`: reads that agents use today, found by grepping the Mail shim and hooks for the paths they call. The list is written in the PR description for the verifier.

- [ ] **Step 1: Write the failing tests:**
  - `test_every_read_route_classified`: the set difference both ways is empty;
  - `test_anonymous_read_401_everywhere_but_public` (it walks every `user`, `admin` and `agent_or_user` route with ids `0`, asserts 401 and never a 200 or 500, and runs with sign-in faked on);
  - `test_member_gets_admin_reads_403`;
  - `test_mail_session_reads_agent_routes_only`;
  - `test_emergency_key_reads_and_writes_with_signin_on`;
  - `test_health_up_down_only_with_signin_on`;
  - `test_health_unchanged_with_signin_off` (the `test_test_instance.py` pins pass unchanged);
  - `test_readonly_ticket_needs_signin_when_on`;
  - `test_shim_ticket_with_mail_session_still_works`;
  - `test_signin_off_reads_unchanged` (step 1's literals, plus the S1-a2 probe run against the ASGI app);
  - a removal probe for `require_read_authority` (detaching it from one router makes `test_anonymous_read_401_everywhere_but_public` fail).
- [ ] **Step 2: Run** `pytest tests/users/test_read_authority.py tests/test_test_instance.py -v` → FAIL. **Step 3: Implement.** **Step 4: Run** `pytest tests/ -q` → PASS (the full suite, because this touches every router).
- [ ] **Step 5: Commit** `feat(users): reads require sign-in once configured (#1962)`.

### Task 4 (S2-d): Web sign-in

**Ready:** after S2-b and S2-c.

**Files:**
- Create: `frontend/src/features/auth/{SignInPage.tsx, AuthCallbackPage.tsx, useSession.ts, api.ts, types.ts}`; `frontend/tests/auth.test.tsx`; `frontend/e2e/lane-f/signin.spec.ts`.
- Modify:
  - `frontend/src/lib/api.ts`: send `X-Synth-City-User-Session` when a session exists. The operator-key header is sent only when the user chose "Use emergency key".
  - `frontend/src/App.tsx`: the routes `/sign-in` and `/auth/callback`. When `/auth/me` answers 401 `signin_required`, redirect to `/sign-in`.
  - `frontend/src/components/layout/` header: "signed in as `<login>`" with a sign-out button.
  - `frontend/src/lib/browserStorageMigration.ts`: the new key.

**Interfaces:**
- `sessionStorage` key `synthCityUserSession`.
- `AuthCallbackPage` reads `code` and `state` from the URL, then **immediately** calls `history.replaceState` to remove them from the URL, before posting them to `/auth/github/web/complete`. It stores the token, then navigates to the saved `returnTo`, which must be a same-origin path.
- The sign-in page shows "Sign in with GitHub", plus a secondary "Use emergency key" that opens today's key prompt. It shows `not_admitted` and `github_identity_mismatch` in plain words.

- [ ] **Step 1: Write the failing tests:**
  - Vitest:
    - the callback strips `code` and `state` from the URL before the request resolves;
    - an external `returnTo` falls back to `/`;
    - the session header is sent and the key header is not, after sign-in;
    - sign-out clears storage and calls `/auth/sign-out`;
    - a 401 `signin_required` redirects to `/sign-in`.
  - e2e against the backend with the faked GitHub (a test-only base URL served by the e2e fixture): sign in, see the Teams page, sign out; also at 390 px.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement,** following the CLAUDE.md UI conventions. **Step 4: Run** `npm test` and the e2e spec → PASS. Then check in a browser at desktop and 390 px, light and dark.
- [ ] **Step 5: Commit** `feat(web): sign in with GitHub (#1962)`.

## Delivery (revised)

| Item | Scope | Ready when | Notes |
|---|---|---|---|
| **S2-a** | Task 1: sessions, `actor_credential` (R6), own-session routes with their `ROUTE_AUTHORITY` entries, revocation on removal | after S1-e | |
| **S2-b1** | Task 2's web flow (R3, R5), add-user pinning, bootstrap claim and unclaim (R2), sign-in settings (R1) | after S2-a | Unblocks IH-5b. PKCE is checked with the test App before merge. |
| **S2-b2** | Task 2's device flow (R4) | after S2-b1 | Unblocks the TUI device flow (outside agent). |
| **S2-c1** | Task 3's `READ_AUTHORITY` table, the enumeration and no-overlap tests, and `require_read_authority` attached at the app (R7). Nothing is refused while sign-in is off. | after S2-a | |
| **S2-c2** | Task 3's `/health`, `factory_read_visibility`, tickets, the agent and Supervisor clients (R8), and the anonymous-read and anonymous-write walks (R1) | after S2-c1, S2-b1 and IH-3 | Runs the full suite. |
| **S2-d** | Task 4: web sign-in, with R3's browser half and R9 | after S2-b1 and S2-c2 | Unblocks step 3's "enable actions by role". |

The S1-a2 probe's allowed diff grows to include the step 2 routes (404 `signin_not_configured` with sign-in off; they are `open`, so they are not probed).

**Release acceptance** (campaign design §7.2), on the isolated instance with the Director's test OAuth App:
1. The emergency key claims the bootstrap login, shown with its account id and avatar. That login signs in through the browser, and is an admin and a Director of every team.
2. A member added by login signs in through the device flow (curl, or the TUI if ready).
3. An anonymous read gets 401; `/health` shows only the status.
4. The member is refused a team action (403 `not_team_director`).
5. The emergency key still works and is audited as `emergency_key`.
6. Removing the member ends their session at once.

**Left to the builder:** the session list UI (only the API is in scope), copy wording, and fixture design.
