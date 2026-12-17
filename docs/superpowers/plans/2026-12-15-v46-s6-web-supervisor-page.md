# S6: Web Supervisor page — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax. #2330 is split into four items and four PRs into `release/v4.6`: **S6a (mockup) → S6b (page and lifecycle) → S6c (terminal) → S6d (screenshots and admin)**. Gate A approved this plan on 2026-12-15, after an independent review.

**Goal:** A signed-in Director opens "Supervisor" in the web app and sees their own Supervisor: launch, stop, restart and resume it; watch and type into its terminal; paste a screenshot. Directors who may watch see it read-only. Admins see every Supervisor (watch only) and assign owners to unowned actors.

**Architecture:** A new feature module `frontend/src/features/supervisor/` on the S4 routes (`/supervisor-sessions`) and the S5 routes (terminal ticket, WebSocket, attachments, paste). The list of sessions a user may watch comes from S5a-1 (`GET /supervisor-sessions` with `my_role`); **S6 adds no backend code.** The terminal uses `features/cc-bridge/useTerminal.ts` through a new `attachTo` entry point that exposes control messages and close codes and never sends `resize`.

**Tech Stack:** React 19, Vite, TypeScript strict, shadcn/ui, Tailwind 4, xterm.js (as `TerminalView.tsx`), Vitest + Testing Library, Playwright (`frontend/playwright.config.ts`, specs under `frontend/e2e/`).

**Spec:** design §Connecting to your Supervisor (Who, Screenshots, Launch/stop/reconnect/resume, Clients: web), §A Supervisor belongs to a user, §Where the Supervisor runs ("Waiting for input"; duplicate runs). S6b depends on S4c and S5a-1; S6c on S5c; S6d on S5d.

## Global Constraints

- Campaign plan; area label `v46-ui`.
- **Mockup first:** S6a is its own item. The Director approves it before S6b starts.
- `CLAUDE.md` UI conventions: `CLICKABLE_CARD`, `MODAL_SIZES`, `MarkdownRenderer`. ESLint and `tsc --noEmit` clean.
- The page never shows a token, ticket, pane id, PID, checkout path or harness session id. It may show provider, model, state, started time, "Waiting for input" and the teams the Supervisor serves.
- API error codes map to fixed text (server text never rendered raw): `supervisor_session_active`, `external_supervisor_recent` (offers "I stopped it" → `confirm_external_stopped`), `team_has_other_supervisor`, `supervisor_identity_unproven`, `supervisor_resume_unverified`, `supervisor_writer_busy`, `supervisor_terminal_not_allowed`, `supervisor_sessions_require_signin`, `supervisor_pane_fenced`.
- Sign-in off: the page is not in the navigation; the route shows "Supervisor sessions need sign-in".

**States (mockup and tests):** no Supervisor yet (Launch); starting; running (watching); running (typing, you hold the writer); running, someone else types (another tab, a paste or break-glass); you lost the writer; waiting for input; stopped; lost ("the pane was lost; launch again"); failed launch; external Supervisor checked in recently (confirm dialog); admin view of another user's Supervisor (watch only); Director allowed to watch; not allowed (no terminal, a sentence why); unowned actors (admin).

## Review Focus

1. A Director who may only watch never sees a Type control, and a crafted `mode` message is refused by the server (S5c) and shown as "You can watch this Supervisor but not type". (S6c.)
2. The connection closes with 4401 while typing: the page shows "Sign in needed", leaves typing mode and does not retry the old ticket. (S6c.)
3. Launch pressed twice quickly: one request; a 409 `supervisor_session_active` shows the running session. (S6b.)
4. Typing in the terminal does not trigger the app's shortcuts (QuickSwitcher, leader shortcuts). (S6c.)
5. At 390 px the controls fit with no horizontal page scroll; the terminal may scroll. (S6c.)

---

## S6a: Mockup (approval gate; a document item)

**Files:** `docs/superpowers/mockups/v4.6/supervisor-page.html`; `docs/superpowers/mockups/v4.6/png/supervisor-page-{light,dark}-{1440,390}.png`. Align with `docs/superpowers/mockups/v4.5/directors-states.html` and `team-director.html`.

- [ ] **Step 1:** A static mockup with every state above and a state switcher, using the app's tokens.
- [ ] **Step 2:** Screenshots at 1440 and 390, light and dark.
- [ ] **Step 3:** Open the PR as a draft with the PNGs; the Leader asks the Supervisor for the Director's approval; the PR records the approval link. Merge after approval.

## S6b: Page shell, status and lifecycle (≈350 lines)

**Files:**
- Create: `frontend/src/features/supervisor/api.ts`, `types.ts`, `SupervisorPage.tsx`, `SupervisorStatusCard.tsx`, `LaunchDialog.tsx`, `useSupervisorSessions.ts`
- Modify: `frontend/src/App.tsx` (route `supervisor` under `MainLayout`), `frontend/src/components/layout/navTable.ts` ("Supervisor", signed-in users, sign-in on)
- Test: `frontend/src/features/supervisor/SupervisorPage.test.tsx`, `api.test.ts`

**Interfaces:** `listSupervisorSessions()` (`GET /supervisor-sessions`, rows with `my_role`), `getSupervisorSession(id)`, `launchSupervisor(req)` (`POST /supervisor-sessions`, fields exactly as the merged S4a schema), `stopSupervisor(id)`, `restartSupervisor(id, mode: 'resume' | 'plain')`. Field names are copied from the merged backend schema. Polling every 5 s while visible, and right after any action.

- [ ] **Step 1:** Failing tests: each lifecycle state renders its text and controls; the own Supervisor is first, then watchable ones (by `my_role`); Launch builds the request from the dialog; double click sends one request; each error code maps to its text; `external_supervisor_recent` resends with `confirm_external_stopped: true`; Stop and Restart call their routes; no token, pane id or path in `document.body.textContent` for a fixture that contains them.
- [ ] **Step 2–4:** `cd frontend && npm test -- supervisor` FAIL; implement; `npm test`, `npm run lint`, `npx tsc --noEmit` PASS.
- [ ] **Step 5:** Commit `feat(web): the Supervisor page with launch, stop and restart`.

## S6c: The Supervisor terminal (≈400 lines)

### Task 1: `attachTo` in `useTerminal`

**Files:** Modify `frontend/src/features/cc-bridge/useTerminal.ts`. Today it exposes no close code or control message, sends `resize` at lines 231, 267 and 316, and never sends `mode`. Add:
- `attachTo({ fetchTicket, url, onControl(msg), onClose(code, reason), noResize: true })` returning `{ sendControl(msg), detach() }`;
- with `noResize`, none of the three `resize` sends run;
- text frames that parse as `{"type": ...}` go to `onControl` (including `closed`, `writer_busy`, `writer_lost`, `pane_busy`, `input_limited`); `onClose` gets the code from the `closed` frame if one arrived, else the WebSocket close code;
- the existing `attach(target, mode, credential)` is unchanged.

- [ ] **Step 1–4:** Failing tests: `attachTo` opens with subprotocol `deck-terminal.<ticket>`; no `resize` with `noResize` (after open, fit and a window resize); control frames reach `onControl` and are not written to the terminal; the code from `closed` wins; `sendControl` sends JSON; the existing cc-bridge tests unchanged and green; key events in the terminal do not reach `QuickSwitcher` or the leader shortcuts. Implement, run.
- [ ] **Step 5:** Commit `refactor(web): the terminal hook attaches to any ticketed WebSocket`.

### Task 2: Watch and type

**Files:** Create `frontend/src/features/supervisor/SupervisorTerminal.tsx`; `api.ts` gains `fetchSupervisorTicket(id, purpose: 'watch' | 'type')` (`GET .../terminal-ticket?purpose=`), `supervisorTerminalUrl(id)`. **Test:** `SupervisorTerminal.test.tsx` with a mock WebSocket.

- Owner: a `type` ticket, opened watching; "Type" sends `{"type":"mode","readOnly":false}`; `writer_busy` shows who holds it and stays watching; `writer_lost` leaves typing mode with "Someone else took over typing"; "Stop typing" sends `readOnly:true`.
- `my_role: "watch"`: a `watch` ticket, no Type control.
- Close: 4401 "Sign in needed" (no automatic retry); 4404 "The Supervisor's pane is gone"; 4403 "Not allowed"; 1001/1006 one reconnect with a fresh ticket after 2 s, then a Reconnect button.
- "Waiting for input" from the session view above the terminal.

- [ ] **Step 1–4:** Failing tests per bullet; implement; `npm test`, lint, tsc.
- [ ] **Step 5:** Commit `feat(web): watch and type into your Supervisor`.

### Task 3: Visual check

- [ ] Playwright against a seeded test instance: running-watching, typing, someone-else-typing, waiting-for-input, lost, at 1440 and 390, light and dark; compare with the approved mockup; screenshots in the PR. The spec goes under `frontend/e2e/` following its existing layout and `feature-map.json`.

## S6d: Screenshots and the admin view (≈250 lines)

### Task 1: Paste a screenshot

**Files:** `frontend/src/features/supervisor/SupervisorAttachments.tsx`, following `features/cc-bridge/ImageAttachmentDialog.tsx`; `api.ts` gains the S5d routes. **Test:** `SupervisorAttachments.test.tsx`.

- Owner only: upload → list → Paste (optional "submit") → delete; busy shows the `supervisor_writer_busy` text.
- [ ] **Step 1–5:** Failing tests, implement, run; commit `feat(web): paste a screenshot into your Supervisor`.

### Task 2: Admin view and unowned actors

**Files:** `SupervisorPage.tsx` (admin: all running Supervisors with owner names, watch only); `UnownedSupervisors.tsx` on the S1a admin assign route (path and body from the merged code). **Test:** `AdminSupervisors.test.tsx`.

- [ ] **Step 1–5:** Failing tests: admin sees every session and gets watch tickets only; assigning calls the route and refreshes; each S1a refusal code has text; a non-admin never sees these sections. Implement, run; commit `feat(web): admins see every Supervisor and assign owners`.

## Acceptance for S6

- The Director approved the mockup before S6b.
- Tests, lint and type checks pass; the Playwright screenshots match the mockup.
- The two-user rehearsal's web bullets (Gate C) run from this UI with no API calls by hand.
