# v4.5 campaign design: a shared factory's foundation, and installation health

**Status:** approach A approved by the Director on 2026-12-05. Builds on `2026-12-04-multi-user-factory-design.md` (the model) and the installation-health design (#978).

## 1. Intent

v4.5 ships the **foundation** of a factory that several developers can share. It also ships **installation health**: one place that says whether a factory is set up correctly and how to fix it.

- **Multi-user is switched off by default.** A factory with no sign-in configured behaves exactly as today (the multi-user design's goal 7 and decision 6). A second person using the factory is **not** required at release. The Director confirmed this on 2026-12-05.
- **Installation health in 4.5 is project 1 only:** the check catalogue and its fixes, plus two read-only views from the design, **A. Settings in force** and **B. Autonomy readiness** (Director, 2026-12-05). Team kits (C), timing overrides (D), the installer, upgrades and Quick start (E–P) stay in 5.0.

## 2. Goals

- **Step 1 (#1961):**
  - users with admin and member roles, and a set of Directors per team;
  - one "who is acting" resolver used by every write guard;
  - the operator key becomes the first admin, a Director of every team;
  - the audit log records the acting user;
  - a single-user factory is unchanged.
- **Step 2 (#1962):**
  - GitHub sign-in through the browser OAuth flow and the device flow, with a login allowlist and header-token sessions;
  - reads require sign-in **only once sign-in is configured**;
  - the operator key becomes the emergency key;
  - terminal tickets are issued to signed-in users.
- **Step 3 (#1963), web UI:**
  - a team's Directors and creator are shown;
  - Directors can be added and removed, and admins can add themselves;
  - actions are enabled by role.
- **Step 3, TUI client:** the outside TUI agent builds the device-flow sign-in and Director views against step 1's and step 2's APIs, under "option A". It is reviewed by the Supervisor, outside the factory campaign.
- **Installation health:**
  - checks with a result and a fix for each;
  - Settings in force;
  - Autonomy readiness;
  - new checks for the multi-user state (below).

## 3. Non-goals and anti-goals

**Non-goals:**
- steps 4 (a team's own GitHub identity) and 5 (Supervisors as delegates) — v4.6;
- the managed Supervisor launcher (PR 3 of #1943);
- Android sign-in, which becomes possible after step 2 as a separate Android milestone;
- team kits and the installer.

**Anti-goals** (a failure even if it works):
- an upgraded single-user factory behaves differently anywhere except the one intended refusal recorded in the step 1 plan (operator key plus Mail session on a former `require_operator` route → 403);
- any credential in an environment variable, a log, test output or a tmux environment;
- a read route that stays open once sign-in is configured;
- installation health that changes settings by itself. Fixes are explicit, Director-run actions or printed commands.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **One campaign.** Installation health runs alongside the multi-user chain from launch. Step 2 and step 3 (web) become ready as their dependencies merge. **No mid-campaign factory upgrade.** | One long campaign, set by the length of the chain, but builders stay busy. Multi-user is exercised on the isolated instance during the campaign, and on the live factory only at release. |
| B | Two campaigns: backend (steps 1–2 and health), then clients (step 3) | Shorter, safer pieces, but twice the setup and release cost for a small step 3. |
| C | Multi-user only; health in 4.5.1 | Most focused, but builders idle on the strict chain, the v4.4.2 problem. |

## 5. Scope and dependencies

The items are planned as **one PR each, under 1,500 changed lines**, following the v4.4.3 pace decisions.

| Part | Items (planned sizes) | Ready when |
|---|---|---|
| Installation health | 8 items: IH-1, IH-2a, IH-2b, IH-3, IH-4a, IH-4b, IH-5a, IH-5b (plan `docs/superpowers/plans/2026-12-05-installation-health.md`) | IH-1 at launch; IH-2a and IH-2b after IH-1; IH-3 after both; IH-4a after IH-3; IH-4b after IH-4a; IH-5a after S1-d; IH-5b after S2-b1. Step 2's reads item comes after IH-3. |
| Step 1 | 7 items, S1-a1, S1-a2, S1-b, S1-c1, S1-c2, S1-d, S1-e (Delivery section of `docs/superpowers/plans/2026-12-04-multi-user-step1-users-roles.md`) | S1-a1 at launch; S1-a2 and S1-b after S1-a1; then S1-c1 → S1-c2 → S1-d → S1-e. Step 2's sessions item after S1-b; IH-5a and step 3 (web) after S1-d. |
| Step 2 | 6 items, S2-a, S2-b1, S2-b2, S2-c1, S2-c2, S2-d (Delivery section of `docs/superpowers/plans/2026-12-05-multi-user-step2-signin.md`) | S2-a after S1-e; S2-b1 and S2-c1 after S2-a; S2-b2 after S2-b1; S2-c2 after S2-c1, S2-b1 and IH-3; S2-d after S2-b1 and S2-c2. |
| Step 3, web | 6 items, S3-b1, S3-a, S3-b2, S3-b3, S3-c, S3-d (Delivery section of `docs/superpowers/plans/2026-12-05-multi-user-step3-web.md`) | S3-b1 after S2-d; S3-a after S3-b1 and S1-d; S3-b2 after S3-b1; S3-b3 after S3-b2; S3-c after S3-b1 and S2-b1; S3-d after S3-a, S3-b3 and S3-c. |
| Step 3, TUI | outside agent | After S1-d and S2-b2 are on `master` |

**Multi-user checks for installation health:**
- sign-in configured or not;
- the emergency (operator) key present;
- the first admin exists;
- every team has at least one Director;
- the allowlist is not empty when sign-in is on;
- no credential in the controller's or agents' environment.

## 6. Campaign rules (on top of the v4.4.4 charters)

- **Every item that changes authority, sessions, sign-in or migrations is labelled `security`** and gets **both verifiers** (V2 first, then V1, who removes the hold), as in earlier campaigns.
- **Protected areas:** one removal probe for each changed guard (the v4.4.4 charter). The step 1 lockstep test and step 2's route enumeration test must fail when a route is added without an entry.
- **The goal-7 baseline** (step 1, S1-a) is recorded before any behaviour change. Every later multi-user item re-runs it; a diff blocks.
- **No mid-campaign upgrade and no dispatch pause while items are in flight.** Multi-user is tested end to end on the **isolated instance**.
- **Sign-in against real GitHub** needs a GitHub OAuth App registered by the Director for testing. Its client ID and secret reach the isolated instance only through its configuration, never the repository, Mail, logs or environment exports. Unit and integration tests use a faked GitHub.
- **Scope limits are reconciled before launch**: effort, plan estimate and amendments are set for security items, which take more review rounds.

## 7. Release acceptance

1. The live factory upgrades to the tag with sign-in **not** configured. It behaves as before, checked by the goal-7 baseline on the live factory and a normal check-in, and installation health is green or shows only known warnings.
2. On the isolated instance, with sign-in configured against the test OAuth App:
   - an admin and a member sign in through the browser, and through the TUI device flow if the TUI part is ready;
   - an anonymous read gets 401;
   - a member who is not a Director is refused a team action;
   - the emergency key still works and is audited as such.
3. Installation health reports a deliberately broken setting with the right fix, then green after the fix.

## 8. Planning deliverables (before launch, each reviewed by the Director)

1. This design.
2. The installation-health spec refreshed for the 4.5 cut and the multi-user checks (#978), then its plan.
3. The step 1 plan resized into items S1-a1 to S1-e.
4. The step 2 plan (`docs/superpowers/plans/2026-12-05-multi-user-step2-signin.md`).
5. The step 3 (web) plan (`docs/superpowers/plans/2026-12-05-multi-user-step3-web.md`).
6. The v4.5 charters and launch plan.

## 8.1 Mockups

The screens for installation health and steps 2 and 3 are in `docs/superpowers/mockups/v4.5/` (HTML with `?theme=dark`, plus light and dark PNGs). Each plan maps its items to them.

## 9. Left to the builder

The settings named as "left to the builder" in the multi-user design: the session schema and lifetime, session storage per client, revoking a removed user's sessions, and the UI for the allowlist and roles. The exact split of installation-health checks between items. Test fixture design.

## 10. Settled after the builder check (Supervisor's calls, for the Director to check)

- **The bootstrap admin claims a GitHub login.** The step 2 migration lets the first admin attach a GitHub login to the bootstrap user, an admin-only action under the operator key. It is not a new user, so its admin role, its Director memberships of every team and its audit history carry over. The allowlist is the set of users with a GitHub login plus pending invitations (logins only, design decision 7).
- **The goal-7 baseline on the live factory** is a **read-only probe**: a script calling only read routes, plus write routes in their **refusal** paths (missing or wrong key only; a Mail-session refusal needs a real session and writes an audit row, so it is not probed), and only after a preflight proves a key is configured. The rules are in Revision R1 of the step 1 plan. It compares status and `detail` codes before and after the upgrade. The full pytest baseline also runs against a **copy** of the live database on the isolated instance. S1-a delivers both.
- **Configuring sign-in:**
  - The OAuth client ID and secret live in `backend/.env`, like the other secrets. They never come from an exported environment, which tmux leaks.
  - Sign-in is **on** only when both are present **and** an operator key is configured.
  - If they are set without an operator key, the server still starts with sign-in **off**, and installation health fails with that reason.
  - Settings in force shows the state, read-only.
- **`/health` with sign-in on:** `/health` answers only up or down (design decision 6). Reasons and findings move to the authenticated operations-health read. Without sign-in, `/health` keeps its `status`, while IH-3 adds installation reasons (the baseline compares `status` only; §0.1 of the installation design). Step 2's route-enumeration test lists `/health` as the only anonymous route.
- **The environment credential check** covers the operator key, any GitHub token and the OAuth secret. It looks in the **controller process environment** and the **tmux global environment** (a known leak, readable from any pane), not each pane process.
  - A hit anywhere is **required** (fail). Corrected after the Fable review: nothing loads `.env` into the process environment, and children inherit it. See §0.1 of the installation design.
  - If the live factory trips the required check, fixing it is part of the release.
- **Installation health details:**
  - The `doctor` command ships in 4.5. It is a thin client of the same checks, and the installer builds on it later.
  - The layout comes from a new `InstallationLayout` and its layout file (IH-1). This corrects an earlier note here; see §0 of `2026-11-24-installation-v45-design.md`. `InstallationProfile` is strict, private and maintenance-only.
  - Both modes are checked; each check declares its mode.
  - Checks run in the background with a cached result and raise `OperationsFinding`s (#941).

## 11. Director decisions after the builder check (2026-12-05)

- **#1292 moves to v4.6, with step 5.** Tying external actors (Supervisors) to teams, enforcing it on the Mail routes, fail-closed actor creation, and refusing stale or invalid Mail-session writes are all step 5 of the multi-user design. 4.5 keeps steps 1–3 and installation health, and the single-user factory stays unchanged.
- **Installation-health fixes in 4.5 are printed commands** for the agent user's files, plus one-click fixes only where the controller can already act. Extending the privileged `agent-config` helper and its sudoers rule (decision H of the health design) moves to **5.0**, with the installer.
