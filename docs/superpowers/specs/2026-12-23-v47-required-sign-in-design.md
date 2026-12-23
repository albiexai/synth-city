# Required sign-in (v4.7)

Status: **approved by the Director on 2026-12-23.** An implementation plan follows, with its own review. Revision 2 answers two independent reviews (2026-12-23); the Director answered their two open questions the same day (decisions 4 and 5). It builds on [the multi-user factory design](2026-12-04-multi-user-factory-design.md).

## Intent

From v4.7, everyone who uses a factory has an account and signs in. Today a factory runs in one of two modes, with or without sign-in, and every feature that touches authority has to be right in both. Removing the second mode makes the code simpler and the rules the same everywhere. The Supervisor on the phone and the conversation route already need it.

It must not make the first start hard, and an upgrade must not lock anyone out.

## Decisions (Director)

1. **Sign-in is required from v4.7** (2026-12-15). Running without it is no longer supported.
2. **Local sign-in comes first** (2026-12-22). A one-time link, opened on the factory's own computer, signs you in as the first admin. GitHub sign-in is still needed for other people, other computers and the Android app. Passwords and GitHub-only were rejected.
3. **People choose whether to stay signed in** (2026-12-23), with a "Keep me signed in on this computer" box. For local sign-in it is ticked, for up to 30 days. For GitHub sign-in it is not ticked; ticked, it lasts up to 7 days, also when the factory is not used.
4. **Agent teams and Agent Mail need Linux or WSL from v4.7** (2026-12-23). The factory can prove which agent sent a message only on Linux. On native Windows the controller does not start, before 4.7 or after it; use WSL. On native macOS the configuration pages may work, but this is not tested. The limits are documented and native macOS support is a backlog issue; 4.7 spends no time on it.
5. **Agent Mail is for agents that belong to a team** (2026-12-23). An agent started outside a team no longer has Mail. A team's external Supervisor keeps it.

## Approaches considered for getting in before GitHub is set up

- **GitHub only.** One way to sign in, but a first start needs a GitHub OAuth App, an HTTPS address and five settings, and an upgrade locks people out until that is done.
- **Local sign-in first (chosen).** A small second way in, to the same accounts and sessions.
- **A password.** No GitHub needed, but the factory would have to store, reset and protect passwords.

## Current state

- Sign-in is on only when five settings are present: the OAuth App's id and secret, the operator key, the public HTTPS address and Mail capability tokens (`missing_signin_settings`). Otherwise every read is open. Writes need the operator key; when there is no key, some are open and others are refused.
- `signin_enabled()` is checked in about twenty backend files. A second switch, `mail_capability_tokens_required`, has its own two modes and is checked in about fourteen. The web app and the terminal client have two modes as well.
- Every factory already has a first admin, the bootstrap admin, who directs the teams that existed when it was created and cannot be removed.
- The browser keeps a session in one tab (`sessionStorage`). A session ends after 12 idle hours or 7 days.
- 51 of 348 backend test files mention sign-in; most of the suite runs without it. With sign-in required, 82 files with 807 tests fail until they are moved.

## Local sign-in

- **A command makes the link:** `synth-city sign-in`, run on the factory's host as the user that runs the controller. On a Dedicated installation the administrator runs it through `sudo`. The code works once, for 10 minutes, and a new one cancels the previous one.
- **How the code is handled:** the command writes only its hash to the factory's database. The link carries the code after a `#`, so it does not reach the server's log, and the page redeems it when the person confirms. The code is never a command-line argument, and the link is printed only to a terminal.
- **When it appears:** the start script (`dev.sh`) runs the command once the web app is up. `install.sh` starts nothing, so it only names the command. So does the sign-in page of a factory that runs as a service.
- **Local means:** the request comes from the same computer, is addressed to `localhost` or a loopback address, comes from a page with such an address, and carries no sign of a proxy. The same rule applies to redeeming the code, to every later request and to terminal tickets. This refuses direct network access, a page that points its own name at the factory (DNS rebinding), and proxies that announce themselves.
- **What that rule cannot do:** a proxy on the same computer that hides itself looks local. The code is the real protection. The docs require a remote address to go through a proxy that forwards the original address, and an installation check warns when the public address accepts local sign-in.
- **An SSH tunnel works,** on purpose: the person still needs a code from the host.
- **Who you become:** the bootstrap admin, and the audit trail says "local sign-in". Once a person has linked their GitHub login to that account, local sign-in acts as that same account. A local session may link and unlink that login, which today needs the emergency key.
- **It stays available after GitHub is set up,** as a way back in when GitHub or its settings fail. The docs say plainly that whoever controls the controller's OS account can become the first admin, and that the audit trail cannot tell which person it was.
- **The terminal client** can sign in with a code on the same computer. The Android app cannot; it needs GitHub sign-in, as today.
- **With local sign-in only,** everything on that computer works, including the factory-launched Supervisor. Adding other people needs GitHub sign-in, and the Users page says so.

## Staying signed in

- Unticked, a session behaves as today: one tab, 12 idle hours, 7 days.
- Ticked, the browser keeps it for all tabs of that address, also after it is closed. It has a fixed end, 30 days for local sign-in and 7 for GitHub, and no idle limit. A factory's own shorter limit still wins. The controller stores the choice with the session and enforces it everywhere, live terminals and browser Mail included. Phones and terminal clients keep their own limits.
- **One identity per browser.** Signing in with the box ticked replaces the remembered session in every tab. A tab with its own unticked session or the emergency key keeps using that until it signs out, and then asks before using the remembered one.
- **Sign out** ends the session on the controller and in every tab that shares it, and says so if the controller could not be reached.
- **Sign out everywhere** is new: it ends all of a person's sessions, browser Mail credentials and live terminals. `synth-city sign-in --end-all` does the same for the first admin from the host.
- Only the session is remembered. The emergency key and Mail credentials stay in one tab.
- **On the development server's port the box starts unticked,** because another project may later be served from the same address and could read what the browser stored.
- **Accepted risk:** whoever obtains a remembered session, through injected script or an unlocked browser, has that person's full authority until it ends, including admin actions and terminals. The box says to use it only on your own computer.

## Upgrading a factory that runs without sign-in

1. The release notes start with the platform and Mail changes (decisions 4 and 5). Teams, history and settings stay as they are, and the bootstrap admin keeps directing its teams.
2. **The upgrade is done with nothing in flight.** Agents that were launched without sign-in lack the context that Mail then requires, so they are stopped, relaunched after the upgrade and checked. A check before the upgrade lists the agents and unfinished items that stand in the way.
3. After that, dispatch, reviews and merges go on with nobody signed in.
4. You sign in locally, and set up GitHub sign-in when you want it. Half-finished GitHub settings never switch GitHub sign-in on by themselves, and the Users page shows who would be let in.
5. **No operator key is created.** The key becomes optional: local sign-in is the way back in. An existing key keeps working as the emergency key.
6. **Any address other than localhost needs GitHub sign-in,** or an SSH tunnel. The upgrade notes say this first.
7. **The terminal client must be upgraded with the factory.** A v4.6 client stops sending the operator key as soon as sign-in is on, and cannot sign in without GitHub. The factory's own scripts and checks are updated in the same release.
8. Outside tools keep their Mail tokens, but one that is not a team's Supervisor no longer sees the member list and cannot send. A script that reads the factory without a credential is told to sign in.
9. A setting that goes away is still accepted, and ignored, for at least one release. Today an unknown line in `backend/.env` stops the controller from starting.

**Going back to v4.6** is supported with a procedure, tried on a copy before the release: end all local sessions, restore the previous settings and code, and check access. Local sessions are stored so that v4.6 cannot accept them, because it does not know that they are only valid locally.

## Removing the old mode

- Two questions are separated: "is someone signed in", which is always asked, and "is GitHub sign-in available", which depends on the settings. `/auth/status` reports both, and keeps `signin_enabled`, always true, for older clients.
- Every read needs an account, an agent's own credential or the emergency key. A short list stays open: the liveness check at `/health`; the static web app, and `/` when there is no web build; the sign-in pages and their calls; the callbacks, `/mcp/auth/callback` included; and the agent routes that check the pane or the token themselves. The start script moves to that liveness check, because the one it uses today will need sign-in.
- Mail capability tokens are always required, and the switch goes away.
- The rule "no operator key means anyone may write" goes away.
- The installation checks and the guides drop the "sign-in is off" case. Checks for the Supervisor's own service no longer depend on GitHub settings.

**Order of work.** Each step leaves a working factory:

1. Separate the two questions, behind a switch that is off by default, and add local sign-in and staying signed in.
2. Turn the switch on for a copy of a real factory without sign-in, and try the upgrade and the way back.
3. Move the tests, area by area, together with the code they cover. There are separate helpers for nobody, a member, a Director, an admin, the emergency key and an agent, so that a missing check cannot hide. This is a large step: 89 test files send requests and 126 touch the API.
4. Remove the switch and the old mode from the backend, the web app and the terminal client.

Step 4 lands before the conversation route changes the same files.

## Non-goals

- Passwords, passkeys, other identity providers and organisation allowlists.
- Public access without a private network.
- Agent teams and Mail on native macOS and Windows, including a mode without the check. That mode was considered: it would keep part of the old behaviour and its tests, and needs a Mac to try it on.
- Access tokens for scripts. A person's own administrative scripts may use the emergency key, as today. Supervisors may not (decision 9 of the 2026-12-13 design).
- A new permission model: roles and Directors stay as they are.

## Known limits

- **On a one-user install, an agent can sign in as the admin,** because agents run as the same user and can run the command. They can already read the operator key there. A Dedicated installation keeps the two users apart.

## Before building

- **Spike:** local sign-in through the start script and the development server, WSL with a browser on Windows, an SSH tunnel, direct access from another computer, and a proxy on the same computer that announces itself. The first three work and the last two are refused.
- **Agents:** for each supported harness, an upgrade of a copy with relaunched agents, and one item taken from dispatch to merge with nobody signed in.
