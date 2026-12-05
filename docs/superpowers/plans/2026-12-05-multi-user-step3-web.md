# Multi-user step 3 (web): team Directors and actions by role (v4.5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In Synth City each task is **one v4.5 campaign work item and one PR under 1,500 changed lines**, labelled `security` (V2, then V1, who removes the hold).

**Goal:** In the web UI:
- every team shows its Directors and who created it;
- a Director adds and removes Directors, and an admin can add themselves;
- admins manage users;
- a signed-in person sees a team's actions enabled only where their role allows them, and acts with their own session instead of the shared key.

With sign-in off, the UI behaves exactly as today.

**Architecture:**
- **One permission source:** `GET /auth/me` returns the principal, its role and the teams it directs.
- **One hook**, `usePermissions()`, answers `canAct(holder, presetId?)`.
- **Credentials:** today's Director-key flow (`useOperatorTokenFlow`, used by 21 components) is extended. With a session it runs the action under the session without prompting. With no session it prompts for the key exactly as today. Every request builds its credential headers through **one** helper, so a session and a key can never be mixed by accident.
- **The backend stays the authority.** The UI only hides or disables what the backend would refuse, and still shows any 403 that comes back.

**Tech Stack:** React 19, TypeScript, Vite, shadcn/ui, Tailwind 4, Vitest, Playwright. One small backend change (a field on `/auth/me`).

**Spec:**
- Issue #1963.
- `docs/superpowers/specs/2026-12-04-multi-user-factory-design.md` ("Teams and Directors", "Who holds today's Director actions", decisions 3 and 7).
- `docs/superpowers/specs/2026-12-05-v45-campaign-design.md` §5 and §7.
- The APIs come from the step 1 plan (Task 6 routes, error codes, the `ROUTE_AUTHORITY` holders) and the step 2 plan (`/auth/me`, sessions, R2 pinned identities, R9 the shared header helper).

## Global Constraints

- **Sign-in off** (`/auth/me` answers 404 `signin_not_configured`, or 401 with no session): every action is enabled, and the key prompt works as today. The existing Vitest and e2e suites pass unchanged.
- **The emergency key** (key stored, no session): everything is enabled, as today. The header shows "Emergency key" so the person knows actions are audited that way.
- **No credential mixing:**
  - A request carries **either** `X-Synth-City-User-Session` **or** `X-Synth-City-Operator-Token`, never both.
  - All credential headers come from `lib/authHeaders.ts`.
  - A lint test fails on any `X-Synth-City-Operator-Token` or `X-Synth-City-User-Session` string literal outside that module.
- **Disabled is not hidden:**
  - A disabled action stays visible, with a tooltip saying why ("Only this team's Directors can do this", or "Admins only").
  - For an admin who is not a Director, it also offers "Add yourself as a Director".
  - Read-only data is never hidden.
- **The backend's refusal wins.** A 403 `not_team_director`, `admin_required`, `last_team_director`, `last_admin`, `bootstrap_user_fixed` or `user_exists` is shown in plain words through the existing error map in `lib/api.ts`.
- **UI conventions** (CLAUDE.md): `CLICKABLE_CARD`, `MODAL_SIZES`, and keyboard support on clickable cards. Use the palette tokens only. Check at desktop and 390 px, light and dark.

## Revision 2026-12-05 (after a builder check and an independent Fable review). This section wins over the task text below.

**R1. One credential type, enforced by the compiler.** This replaces the string sentinel.
- `type DirectorCredential = { kind: 'key'; token: string } | { kind: 'session'; token: string }`.
- Every API function that takes a `token: string` today (about 70; most go through `operatorHeaders()` in `features/agent-teams/api.ts:282`) takes a `DirectorCredential`, so the compiler finds every call site.
- `operatorHeaders(cred)` and the inline header sites call `credentialHeaders(cred)` from `lib/authHeaders.ts`. The inline sites are `cc-bridge/api.ts`, `agent-mail/api.ts`, `RepositorySetupPage.tsx`, `BacklogCoordination.tsx`, `actorAuth.ts` and `lib/api.ts`.
- `useDirectorCredential()` (in a `PermissionsProvider`, R3) replaces every **UI-logic** read of the key:
  - `useOperatorKeyStored`, `operatorTokenStored`, `!getOperatorToken()`: 16 files;
  - `requestToken()`: the 7 direct callers;
  - the separate flows in `AgentTeamsPage.tsx:891-935`, `AuditMetricsPanel.tsx:173`, `ProtectedRemedies.tsx:129`, cc-bridge `SessionCard`, `KillSessionDialog` and `TerminalView`.
- **With a session,** `requestToken()` resolves at once to the session credential and never opens the key prompt. A rejected session never clears the stored key.
- **`apiClient` enforces exactly one credential header** at its final merge (`lib/api.ts:164-169`). When both are present it throws `CredentialConflictError`, so a mixed request is never sent.
- **Lint tests** run over non-test `src/` only:
  - no credential header literal outside `lib/authHeaders.ts`;
  - no raw `fetch(` outside `lib/`.
- The interactive terminal ticket uses the session (step 1 S1-e and step 2 S2-c2 accept a principal).

**R2. Modes come from a 200 response, so with sign-in off nothing changes.**
- S2-a adds the anonymous `GET /auth/status` → `{signin_enabled, device_flow_enabled}`, always 200. This plan amends step 2 accordingly.
- **`signin_enabled: false` → mode `signin_off`:**
  - no `/auth/me` call;
  - no mode label;
  - no Users entry;
  - every action enabled;
  - today's key prompt.
  - The **only intended additions** with sign-in off are the Directors panel (S3-a) and "Created by" in the team header. Both are shown with sign-in off; add and remove go through the key prompt.
- **With sign-in on:**
  - a session → `session`;
  - a stored key and no session → `emergency_key`, labelled;
  - neither → `signed_out`, and S2-d redirects.
- `e2e/support/guard.ts` sees no new 4xx, because `/auth/status` is always 200.

**R3. Permissions live in one place.**
- A single `PermissionsProvider` at the app root fetches `/auth/status`, and `/auth/me` once when sign-in is on. Every component reads it through `usePermissions()`.
- **While loading, on an error, or on an unparseable reply, everything is enabled.** The backend decides, so buttons never flash disabled.
- `refresh()` runs on window focus, after any Directors or users write, and on any 403.
- **The `/auth/me` shape,** defined here and added to step 2 S2-a:
  - `{user_id, github_login, display_name, role, credential: "session"|"emergency_key", directed_preset_ids: number[] | "all", github_avatar_url}`.
  - In emergency-key mode, the key is sent on this one read.

**R4. Central handling of 401 and 403,** in `apiClient`, for reads and writes alike:
- **401 `user_session_invalid`:**
  - clear the session only if the token that failed is still the stored one;
  - redirect once to `/sign-in?returnTo=…`, unless the page is already `/sign-in` or `/auth/callback`;
  - the guard resets at sign-in.
- **403:** refresh permissions and rethrow.
- A session request never gets `operator_token_invalid`, because no key header is sent with it (R1).

**R5. Holders.**
- `Holder = 'admin' | 'team_director' | 'any_user' | 'settings'`.
  - `settings` means everyone with sign-in off, and admins with sign-in on.
  - `agent_or_team_director` routes count as `team_director` for a person.
- `canAct('team_director', undefined)` means **admins only**, matching step 1: with no target, admins reach the handler.
- **Directors add:** a Director **or an admin** may add anyone, as the issue says. "Add me" is a shortcut for admins.
- **Preset ids:**
  - campaign components use `campaign.team` (null means unknown, so the admin rule applies);
  - `RepositoryWorkspaces` receives `presetId` from its parent;
  - an agent-bridge pane kill, whose team the client cannot see, stays enabled for any signed-in user, and the backend's 403 is shown.
- **Also gated:** team edit, slots, leader, launch, duplicate (`any_user`), delete (`admin`), Agent Mail setup (`settings`), approvals and dispositions, terminal type and paste, cc-bridge spawn and kill (`admin`), and the settings-family pages (`settings`).
- The PR lists every action and its holder, and the verifier checks the list against `route_authority.py`.

**R6. Reads a member Director needs** (amends step 2 S2-c1's classification). The reads these components make are `user`, not `admin`:
- the team's audit events (`SupervisorBindingDialog`);
- scope limits (`ScopeLimitsDialog`);
- work-item revisions (`WorkItemActions`);
- `GET /users` (the Directors picker).

This follows design decision 6: everyone signed in sees every team. Campaign previews are opened only when `canAct` allows.

**R7. Errors.**
- `last_team_director`, `last_admin`, `bootstrap_user_fixed` and `user_exists` are **409**.
- Backend errors arrive as `detail: {code, …}`. `apiErrorMessage` looks up `detail.code` in the `lib/api.ts` map, and `ApiHttpError` keeps the whole `detail` object, including `last_team_director`'s team ids, which S3-c lists.

**R8. User fields.**
- `GET /users` returns `github_user_id`, `github_avatar_url` and `removed_at` (added to S2-b1's response). The picker leaves out removed users.
- `POST /users` returns the created user.
- S3-c adds the admin-only, read-only `GET /users/github/{login}`, which resolves a login without saving, for "Is this you?" before a bootstrap claim. Its `ROUTE_AUTHORITY` entry is `admin`.
- A team with `created_by_user_id` NULL shows "Created before users".

**R9. Disabled actions need no new dependency.** There is no Tooltip component and no `@radix-ui/react-tooltip`.
- Each panel shows **one** `ReadOnlyNotice` line ("You are not a Director of this team"), plus "Add yourself as a Director" for admins.
- Buttons use `aria-disabled` and `aria-describedby` pointing at the notice.
- This works by touch at 390 px.

**R10. Delivery.** Converting the credentials across every caller cannot be split by folder, because the type change breaks the callers left behind. So:
- **S3-b1** converts all credentials, adds the provider and the central 401/403 handling, with no gating.
- **S3-b2** and **S3-b3** add the gating by folder.

## Revision 2026-12-05b (mockup review, Director-approved). This section wins over the task text and R1–R10.

**R11. The Directors panel is its own section** below the team header, with a stable `#directors` anchor. It is not in the settings area: Edit is disabled for non-Directors, and an admin must be able to reach "Add yourself as a Director".
- With one Director, it collapses to one line with "Manage Directors". With sign-in off that line reads "Director".
- A Director whose `added_by_user_id` is null shows "Added at upgrade to 4.5".
- The remove and remove-yourself confirmations use `MODAL_SIZES.SM`.
- When there is no one left to add, the picker shows "No one else to add".
- A team with a null creator shows "Created by: before users existed".

**R12. "Forget key"** (in S3-b2):
- It appears only in `emergency_key` mode.
- It clears the stored key and any copy in memory, moves to `signed_out` and redirects once.
- It acts in the browser only, so nothing is audited; the guide says so.
- Tests:
  - `test_forget_key_sends_no_key_afterwards`;
  - `test_forget_key_absent_when_signin_off`.

**R13. The Users page** (S3-c):
- A **Directs** column, from `directed_preset_ids` on `GET /users`; S3-b1 adds that field to the backend.
- A **Last sign-in** column for admins only, from step 2 R13.
- Add-user and claim use step 2 R13's preview, and send the previewed `github_user_id`; on 409 `github_identity_changed` they show "changed since you checked it".
- R8's own preview route is dropped.
- The first admin's role is fixed (`bootstrap_user_fixed`). `last_admin` cannot occur while the first admin stays an admin, so it gets no copy.

**R14. Disabled actions:**
- Rename `test_disabled_action_has_reason_tooltip` to `test_disabled_action_has_reason_notice`.
- `whyNot()` returns the panel notice's text.
- An `aria-disabled` control's handler does nothing (test `test_aria_disabled_action_does_nothing`).

**R15. Mockups and palette.**
- **Palette:** only `index.css` tokens. Tinted backgrounds use a token at low opacity (for example `bg-warning/15`, `bg-destructive/10`, `bg-info/10`), and links use `text-primary`.
- **Mockups** (binding for layout and copy; the plan wins on a conflict, noted in the PR):

| Item | Mockups |
|---|---|
| S3-a | `team-director.html`, `directors-states.html` |
| S3-b2 | `team-member.html`, `team-phone.html`, `header-states.html` (Forget key) |
| S3-b3 | the same notice pattern, on the factory and campaign pages |
| S3-c | `users.html`, `users-states.html`, `users-phone.html`, `bootstrap-claim.html` |

## Review Focus

1. **A stale permission view.** Someone removed as a Director in another tab still sees enabled buttons. The click must show the backend's 403 and refresh `/auth/me`. (S3-b `test_403_refreshes_permissions`.)
2. **The last Director removing themselves.** The refusal names the reason, and the list is unchanged. (S3-a `test_last_director_refusal_shown`.)
3. **An admin acting on a team they don't direct.** The actions are disabled, with an "Add yourself as a Director" offer; after adding, they are enabled without a reload. (S3-a/S3-b `test_admin_add_self_enables_actions`.)
4. **A session and a stored key both present.** The session is used, and no request carries both headers. (S3-b `test_session_wins_and_never_both_headers`.)
5. **A removed user's own session.** The next request answers 401 `user_session_invalid`. The UI clears the session and goes to `/sign-in`, without a loop. (S3-b `test_invalid_session_signs_out_once`.)

---

### Task 1 (S3-a): Directors and creator on the team page

**Ready:** after S1-d and S2-a (both on `release/v4.5`).

**Files:**
- Create:
  - `frontend/src/features/agent-teams/TeamDirectorsPanel.tsx`;
  - `frontend/src/features/agent-teams/directorsApi.ts`;
  - `frontend/src/types/users.ts`;
  - `frontend/src/features/agent-teams/TeamDirectorsPanel.test.tsx`.
- Modify:
  - `frontend/src/features/agent-teams/TeamHeader.tsx`: "Created by `<name>`" and a Directors summary (avatars or initials, at most 3, then "+N");
  - `frontend/src/features/agent-teams/AgentTeamsPage.tsx`: the panel in the team's settings area, next to `EditTeamPanel`;
  - `frontend/src/lib/api.ts`: error messages for the codes above.

**Interfaces:**
```ts
// types/users.ts
export interface FactoryUser { id: number; github_login: string | null; display_name: string; role: 'admin' | 'member'; is_bootstrap: boolean; avatar_url?: string | null }
export interface TeamDirectors { created_by_user_id: number | null; directors: { user_id: number; display_name: string; added_at: string; added_by_user_id: number | null }[] }
// directorsApi.ts: built on apiClient, so credentials come from lib/authHeaders.ts
export function listTeamDirectors(presetId: number): Promise<TeamDirectors>
export function addTeamDirector(presetId: number, userId: number): Promise<void>
export function removeTeamDirector(presetId: number, userId: number): Promise<void>
export function listUsers(): Promise<FactoryUser[]>
```
- **The panel:**
  - Lists the Directors with names, when each was added and by whom.
  - **Add**: a picker of non-removed users who are not already Directors.
  - **Remove**: a confirm dialog (`MODAL_SIZES.SM`).
  - **Add me**: shown to a signed-in admin who is not a Director.
- **Gating:** add and remove use `canAct('team_director', presetId)` from S3-b, with a local stand-in until S3-b lands, which enables everything. S3-a therefore has no dependency on S3-b.
- **Without sign-in,** the panel shows the bootstrap user, "Director", as the only Director of every team. Add and remove work through today's key prompt.

- [ ] **Step 1: Write the failing tests** (Vitest, with the API mocked):
  - `test_lists_directors_and_creator`;
  - `test_add_director_from_picker_excludes_existing`;
  - `test_remove_director_confirms_then_calls_api`;
  - `test_last_director_refusal_shown`: a 409 `last_team_director` shows "A team needs at least one Director", and the list is unchanged;
  - `test_add_me_shown_only_to_signed_in_non_director_admin`;
  - `test_panel_without_signin_shows_bootstrap_director`.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/features/agent-teams/TeamDirectorsPanel.test.tsx` → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS, then `npm run lint` and `npm run build`.
- [ ] **Step 5: Commit** `feat(web): team Directors and creator on the team page (#1963)`.

### Task 2 (S3-b): Actions by role, acting with the session

**Ready:** after S2-d, which adds the session, `/auth/me` and `lib/authHeaders.ts`.

**Files:**
- Modify (backend):
  - `backend/app/api/v1/auth_sessions.py`: `GET /auth/me` gains `directed_preset_ids: list[int]`. For the emergency key it returns `role: "admin"`, `credential: "emergency_key"` and `directed_preset_ids: "all"`.
  - `backend/tests/users/test_user_sessions.py`: `test_me_lists_directed_presets`.
- Create:
  - `frontend/src/hooks/usePermissions.ts`;
  - `frontend/src/hooks/usePermissions.test.ts`;
  - `frontend/tests/auth-headers-lint.test.ts`.
- Modify (frontend):
  - `frontend/src/lib/authHeaders.ts` (from S2-d): add `credentialHeaders(cred: DirectorCredential)`;
  - `frontend/src/features/agent-teams/useOperatorTokenFlow.tsx`: `withOperatorToken` takes the session path first;
  - the **21 components** that use `useOperatorTokenFlow`/`withOperatorToken` (the list is in `grep -rl useOperatorTokenFlow frontend/src`), plus any of the 18 header literals S2-d did not move: each action gets `disabled={!canAct(holder, presetId)}` and the reason tooltip.

**Interfaces:**
```ts
// usePermissions.ts
export type Holder = 'admin' | 'team_director' | 'any_user'
export interface Permissions {
  mode: 'signin_off' | 'emergency_key' | 'session' | 'signed_out'
  role: 'admin' | 'member' | null
  canAct(holder: Holder, presetId?: number): boolean
  whyNot(holder: Holder, presetId?: number): string | null   // tooltip text, null when allowed
  refresh(): Promise<void>
}
export function usePermissions(): Permissions
// rules: signin_off and emergency_key → always true; session → admin: holder 'admin' or 'any_user' true,
// 'team_director' only if presetId ∈ directed_preset_ids; member: 'any_user' true, 'team_director' as above, 'admin' false
// signed_out → false (the app has redirected to /sign-in anyway)

// authHeaders.ts
export type DirectorCredential = { kind: 'key'; token: string } | { kind: 'session' }
export function credentialHeaders(cred: DirectorCredential): Record<string, string>
```
- **`withOperatorToken`** keeps its signature, so the 21 callers don't change their call shape.
  - When a session exists, it calls `action(SESSION_SENTINEL)`, with no prompt.
  - The per-feature API functions that take `token: string` map the sentinel through `credentialHeaders`. This is a mechanical change, one line per function.
  - A 403 from a session refreshes permissions and rethrows, so the existing error display shows it. It never opens the key prompt.
- **The holder for each action** mirrors `ROUTE_AUTHORITY`:
  - **admin:** external actors, cc-bridge spawn, the factory-wide pause, team deletion, users;
  - **team_director:** autonomy, team dispatch pause, scope settings and limits, Supervisor binding, campaign start, finish, recompute, lessons and asks, delivery policy, work-item recovery, repository workspaces of a team;
  - **any_user:** creating a team.
  - The PR lists each component → holder mapping for the verifier, who checks it against `route_authority.py`.
- **Invalid session:** on 401 `user_session_invalid`, clear the session once and navigate to `/sign-in?returnTo=…`. A guard flag prevents a redirect loop.

- [ ] **Step 1: Write the failing tests:**
  - `usePermissions.test.ts`: every mode × role × holder, including `directed_preset_ids: "all"`;
  - `test_session_wins_and_never_both_headers` (a spy on `fetch` across a session action);
  - `test_signin_off_prompts_for_key_as_today`;
  - `test_disabled_action_has_reason_tooltip`, and the admin "Add yourself" variant;
  - `test_403_refreshes_permissions`;
  - `test_invalid_session_signs_out_once`;
  - `test_admin_add_self_enables_actions` (after S3-a's add, `refresh()` enables the campaign start without a reload);
  - `auth-headers-lint.test.ts`: no credential header literal outside `lib/authHeaders.ts`;
  - backend `test_me_lists_directed_presets`.
- [ ] **Step 2: Run** `cd frontend && npx vitest run` → the new tests FAIL. **Step 3: Implement.** **Step 4: Run** `npm test`, `npm run lint`, `npm run build` and `cd ../backend && pytest tests/users -q` → PASS. The existing tests pass **unchanged**, which proves sign-in-off behaviour.
- [ ] **Step 5: Commit** `feat(web): enable team actions by role and act with the signed-in session (#1963)`.

### Task 3 (S3-c): Users page for admins

**Ready:** after S2-b1 (pinned identities, bootstrap claim) and S3-b (`usePermissions`).

**Files:**
- Create: `frontend/src/features/users/{UsersPage.tsx, AddUserDialog.tsx, BootstrapClaimCard.tsx, api.ts, UsersPage.test.tsx}`.
- Modify: `frontend/src/App.tsx` (`/users`), `frontend/src/components/layout/Sidebar.tsx` (the entry "Users", lucide `Users`, shown to admins and in emergency-key mode).

**Interfaces:**
- **List:** login, avatar, name, role and status, using `GET /users`.
- **Add:** a login and a role (`POST /users`). The dialog shows the account GitHub resolved, its id and avatar, before it closes; a 404 `github_login_not_found` is shown in the dialog.
- **Change role:** `PATCH`, with the `last_admin` and `bootstrap_user_fixed` refusals shown.
- **Remove:** `DELETE`. On `last_team_director`, the dialog lists the teams by name and links to each team's Directors panel.
- **`BootstrapClaimCard`:** shown only in emergency-key mode while the bootstrap user has no login.
  - Claiming (`POST /users/bootstrap/claim`) shows the resolved account and asks "Is this you?" before confirming.
  - Once a login is claimed, an "Undo claim" button (`DELETE /users/bootstrap/claim`) appears, also emergency key only.

- [ ] **Step 1: Write the failing tests:**
  - `test_add_user_shows_resolved_account`;
  - `test_unknown_login_message`;
  - `test_remove_last_director_lists_teams_with_links`;
  - `test_bootstrap_claim_only_with_emergency_key`;
  - `test_claim_shows_account_before_confirm`;
  - `test_users_nav_hidden_from_members`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `npm test`, lint and build → PASS.
- [ ] **Step 5: Commit** `feat(web): users page for admins (#1963)`.

### Task 4 (S3-d): End-to-end acceptance on the faked GitHub

**Ready:** after S3-a, S3-b and S3-c. Uses S2-d's e2e fixture with the faked GitHub.

**Files:** `frontend/e2e/lane-f/multi-user-directors.spec.ts`; `docs/guide/users-and-team-directors.md` (S1-e's guide gains a "Using the web UI" section with screenshots taken from this spec).

- [ ] **Step 1: Write the spec** (issue #1963's acceptance):
  1. As an admin, add a member user, then make them a Director of team A only.
  2. As the member: team B's actions are disabled, with the reason, while its data is readable. On team A, add and remove another Director. Removing the last Director shows the refusal.
  3. As the admin, on a team they don't direct: actions are disabled, "Add yourself as a Director" works, and campaign start becomes enabled.
  4. With sign-in off (a second project in the e2e config): the existing key flow works, and no Users entry is shown to a keyless browser.
  5. Every page above at 390 px: no horizontal overflow.
- [ ] **Step 2: Run** `cd frontend && npx playwright test e2e/lane-f/multi-user-directors.spec.ts` → PASS (written against the merged S3-a to S3-c). **Step 3:** check in a browser at desktop and 390 px, light and dark.
- [ ] **Step 4: Commit** `test(web): multi-user Directors end to end (#1963)`.

## Delivery (revised)

| Item | Scope | Ready when |
|---|---|---|
| **S3-b1** | R1–R4 and R7: the credential type across every caller, `PermissionsProvider`, central 401/403, error mapping, lint tests. Backend: `/auth/me` gains `directed_preset_ids`. No gating. | after S2-d |
| **S3-a** | Task 1: the Directors panel, with R5's add rule, R8 and R9 | after S3-b1 and S1-d |
| **S3-b2** | Gating for `features/agent-teams` (R5, R9) | after S3-b1 |
| **S3-b3** | Gating for `features/factory` (campaign, work items, repository), agent-mail, cc-bridge, terminal and settings pages | after S3-b2 |
| **S3-c** | Task 3: the users page, with R8's preview route | after S3-b1 and S2-b1 |
| **S3-d** | Task 4: end to end. It adds: a signed-in Director starts a campaign **with no key prompt**; an admin adds another user as a Director; and every journey asserts at most one credential header per request. | after S3-a, S3-b3 and S3-c |

**The TUI part of step 3** is the outside agent's work, reviewed by the Supervisor after S1-d and S2-b2 are on `master`. It is not in this plan.

**Left to the builder:** exact copy, avatar fallbacks, and fixture design.
