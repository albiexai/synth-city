# Required sign-in (v4.7)

Status: **draft, not approved.** Items marked *proposed* have not been decided by the Director. It builds on [the multi-user factory design](2026-12-04-multi-user-factory-design.md).

## Intent

From v4.7, everyone who uses a factory has an account and signs in. Today a factory runs in one of two modes, with or without sign-in, and every feature that touches authority has to be right in both. Removing the second mode makes the code simpler and the rules the same everywhere. The Supervisor on the phone and the conversation route already need it.

It must not make the first start hard, and an upgrade must not lock anyone out.

## Decisions (Director)

1. **Sign-in is required from v4.7** (2026-12-15). Running without it is no longer supported.
2. **Local sign-in comes first** (2026-12-22). A one-time link, opened on the factory's own computer, signs you in as the first admin. GitHub sign-in is still needed for other people, other computers and the Android app. Passwords and GitHub-only were rejected.
3. **People choose whether to stay signed in** (2026-12-23), with a "Keep me signed in on this computer" box. For local sign-in it is ticked, for up to 30 days. For GitHub sign-in it is not ticked; ticked, it lasts up to 7 days, also when the factory is not used.

## Approaches considered for getting in before GitHub is set up

- **GitHub only.** One way to sign in, but a first start needs a GitHub OAuth App, an HTTPS address and five settings, and an upgrade locks people out until that is done.
- **Local sign-in first (chosen).** A small second way in, to the same accounts and sessions.
- **A password.** No GitHub needed, but the factory would have to store, reset and protect passwords.

## Current state

- Sign-in is on only when five settings are present: the OAuth App's id and secret, the operator key, the public HTTPS address and Mail capability tokens (`missing_signin_settings`). Otherwise every read is open and writes need the operator key, or nothing at all when there is no key.
- `signin_enabled()` is checked in about twenty backend files. The web app and the terminal client have the same two modes.
- Every factory already has a first admin, the bootstrap admin, who directs the teams that existed when it was created.
- The browser keeps a session in one tab (`sessionStorage`). A new tab has to sign in again. A session ends after 12 idle hours or 7 days.
- About 24 of 348 backend test files mention sign-in; most of the suite runs without it.

## Local sign-in *(proposed details)*

- **A command makes the link:** `synth-city sign-in`, run on the factory's host as the user that runs the controller. It prints an address with a one-time code. The code works once, for 10 minutes. A new link cancels the previous one.
- **When it appears:** `install.sh` and the start script run the command and show the link. A factory that runs as a service cannot show it, and the link never goes to a log. Its sign-in page names the command instead.
- **It works only on the factory's own address,** `localhost` or `127.0.0.1`. The controller refuses a local code or a local session that arrives with another host name or through a proxy, even when that proxy runs on the same computer. An SSH tunnel to the factory works, because opening one already needs an account on that computer.
- **Who you become:** the bootstrap admin. The audit trail says "local sign-in". Claiming a GitHub login later links GitHub to the same admin.
- **It stays available after GitHub is set up,** as a way back in when GitHub or its settings fail. Whoever can run the command can already read the operator key, so it gives no new power.
- **The terminal client** can use the same code when it runs on the same computer. The Android app cannot; it needs GitHub sign-in, as today.
- **With local sign-in only,** everything on that computer works, including the factory-launched Supervisor. Adding other people needs GitHub sign-in, and the Users page says so.

## Staying signed in *(proposed details)*

- Unticked, a session behaves as today: one tab, 12 idle hours, 7 days.
- Ticked, the browser keeps it for all tabs of that address, also after it is closed. The time limit is set and enforced by the controller, not by the browser.
- **Sign out** signs out every tab that shares the session. **Sign out everywhere** and removing a user end remembered sessions too.
- The emergency key is never remembered. It stays in one tab.
- **Accepted risk:** script injected into the web app could read a remembered session for longer than today, and so could anyone using the unlocked browser. The box says to use it only on your own computer.

## Upgrading a factory that runs without sign-in *(proposed)*

1. Teams, history, settings and agents' tokens stay as they are. The bootstrap admin keeps directing its teams.
2. The controller works on with nobody signed in: agents, dispatch and merges do not wait for a person.
3. You sign in locally, and set up GitHub sign-in when you want it.
4. **If there is no operator key, the controller creates one** at its first start, in a file only its own user can read, and the sign-in page says where. An existing key is never changed.
5. Outside tools keep their Mail tokens. A script that reads the factory without a credential gets "sign in needed", and the release notes say so.
6. Someone who opens the factory from another computer over plain HTTP today needs GitHub sign-in or an SSH tunnel. The upgrade notes say this first.
7. A factory with Mail capability tokens turned off gets a clear message before the upgrade, because that setting goes away.
8. Agents that were started without sign-in are tested on an upgraded copy. If their Mail access does not survive, the upgrade notes tell you to restart them at a quiet moment.

Going back to v4.6 keeps working: v4.6 ignores the new sessions and runs without sign-in as before.

## Removing the old mode

- The five-setting check stops meaning "is sign-in on" and means only "is GitHub sign-in available". Every read needs an account, an agent's own credential or the emergency key. The liveness check stays open.
- The rule "no operator key means anyone may write" goes away.
- `/auth/status` keeps its `signin_enabled` field, always true, so that v4.6 clients keep working.
- The installation checks and the guides drop the "sign-in is off" case.

**Order of work.** Each step leaves a working factory:

1. Local sign-in and staying signed in, added while both modes still exist.
2. The upgrade behaviour, tried on a copy of a real factory without sign-in.
3. The test suite moves to a signed-in default, with one shared helper.
4. The old mode is removed from the backend, the web app and the terminal client.

Step 4 lands before the conversation route changes the same files.

## Non-goals

- Passwords, passkeys, other identity providers and organisation allowlists.
- Public access without a private network.
- Access tokens for scripts. Scripts keep using the emergency key, as today.
- A new permission model: roles and Directors stay as they are.

## Known limits

- **On a one-user install, an agent can sign in as the admin,** because agents run as the same user and can run the command. They can already read the operator key there. A Dedicated installation keeps the two users apart.

## Before building

- **Spike:** local sign-in through the start script, the development server's proxy, WSL with a browser on Windows, an SSH tunnel and a proxy on the same computer. It passes when the first four work and the last is refused.
- An independent review by two models, then the Director's approval.
