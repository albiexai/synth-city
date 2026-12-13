# Directors and their Supervisors: v4.6 and v4.7

**Status:** for the Director's approval, 2026-12-13. Reviewed by a builder check; its open questions are answered in Decisions and Known limits. Builds on [the multi-user factory design](2026-12-04-multi-user-factory-design.md) (steps 1–3 shipped in v4.5.0) and the [TUI Supervisor screen and launcher plan](../../plans/tui-supervisor-screen-and-launcher.md) (#1943).

## Intent

Three small factories are planned, each shared by two or three people:

| Factory | Host | People |
|---|---|---|
| Synth City | the Director's machine | the Director; later a second Director with their own teams, or co-directing |
| Tizalia (a rental platform for teachers) | a second machine | two Directors, one or more teams |
| A startup factory | a rented VPS | two founders |

Each person directs teams and works with **their own Supervisor** the way the Director works with theirs today: a full, interactive harness session (type, watch tools run, interrupt, paste a screenshot, approve or refuse). Tizalia goes first, in about two weeks, and waits until this works.

## Goals

1. **A multi-user factory where each Supervisor is its user's delegate.** A Supervisor acts only on teams its user directs, with a bounded set of recovery actions. A factory Supervisor covers teams without one.
2. **A Director connects to their own Supervisor's live session and types into it**, from the web app and the TUI in 4.6, and from the phone in 4.7.
3. **The TUI and the Android app work on a multi-user factory:** sign-in, roles, read-only views, and the Supervisor session.
4. **v4.7:** a Slack bridge so a Director can talk to their Supervisor from Slack; optionally a campaign dependency graph.

## Non-goals

- An installer, HTTPS or public exposure. The three factories are installed by hand, with the Supervisor's help, and reached over a tailnet. These wait for 5.0, with team kits and push instead of poll.
- Phone or TUI writes other than the Supervisor session. Both stay read-only otherwise.
- A team's own GitHub identity (#1964). Each factory serves one product; the factory's identity is enough. Optional in 4.7.
- Rich chat rendering of a harness's history (approach C below).
- Remote-control features of a single harness. Supervisors run on Claude Code with a subscription or on Bedrock, and also Codex; the feature must not depend on one provider.

## Anti-goals (a failure even if it works)

- Through the factory's terminal paths, a Director can type into, or stop, a Supervisor that is not their own, or reach any other terminal on the host by any key sequence. (What a Supervisor's own shell can reach is a known limit, below.)
- A Supervisor acts on a team its user does not direct. The one exception is the factory Supervisor, on teams with no Supervisor of their own.
- A single-user factory changes behaviour before its admin binds a factory Supervisor or launches a managed Supervisor.
- The Supervisor's recovery credential is long-lived, in an environment variable, in a log, or readable by other users' agents after its session ends.
- Slack text reaches a Supervisor from anyone but its owner.

## Current state (origin/master, 2026-12-13)

- **Users and Directors (v4.5):** `FactoryUser`, `UserSession` (browser and device), `TeamDirector`; route authority for writes; reads require sign-in once configured.
- **Supervisor binding:** `PUT /agent-teams/presets/{id}/supervisor` binds an external actor with a compare-and-set on `supervisor_binding_version`. It does not check who owns the actor. External actors have no owning user, except per-browser-tab actors (`browser_user_id`).
- **Terminals:** tickets (`readonly`, `interactive`, `attachment`; single-use, 30 s) and a WebSocket relay that runs `tmux attach-session` on a PTY. Interactive tickets are admin-only on both bridges. The relay enforces read-only by dropping input. The web app (`features/cc-bridge`) and the Go TUI agent picker both attach this way.
- **Managed Supervisor runner (#1958, PR 2 of #1943):** a transient systemd unit per run under a dynamic user, sandboxed (read-only checkout, reporting-only network, no harness login), owning its own PTY with a 48 KiB tail. It has no input path, no stream and no launcher. One live run per external actor.
- **TUI:** the Supervisor screen (#1954) shows check-in health and says "No managed console". The only credential is the operator token.
- **Android:** M17a merged (origin-bound session storage); C0 (#2127) and C1 (merged) in progress; M17b–M19 wait for C0.

## Approaches considered for the Supervisor session

1. **The Supervisor's own terminal on every client (chosen).** The Director attaches to the Supervisor's live terminal: typing in web and TUI (4.6), watching on the phone (4.6) and typing there (4.7). Identical to today's experience, works with every harness, and the factory keeps authority and an audit.
2. **A harness's remote-control app.** Best phone experience at no cost, but not available on Bedrock and outside the factory's authority. Rejected.
3. **A factory chat view over the harness's history.** Rich, but a parser per harness format that breaks when a harness changes. Rejected for now.
4. **Agent Mail as the conversation channel.** Asynchronous, short and text-only: it cannot carry a working session. Rejected. Slack (v4.7) complements the terminal for conversation, it does not replace it.

## Where the Supervisor runs

**Decision (Director, 2026-12-13): a Supervisor runs like a team member, in tmux, owned by its user.** The sandboxed runner (#1958) stays as later work (5.0 or beyond) for stronger isolation.

| | Supervisor in tmux (chosen) | Sandboxed runner (later) |
|---|---|---|
| Reuses | the team launch machinery: provider launch contracts (Claude Code subscription, Bedrock, Codex), plain-then-resume, Mail shims, pane discovery, the terminal relay, bridge attachments | the per-run unit, PTY owner and reservation |
| Missing | user ownership, a confined input path (#2160), a short-lived grant | network policy, harness login in the sandbox, a live input and output stream, a WebSocket relay, attachments |
| Isolation | shares the agent account with the builders (accepted by the multi-user trust model) | a dynamic user per run |

**How it runs:**
- **A Supervisor session per Supervisor actor**, in its own tmux session on the agent tmux server, started under the agent account through the same provider launch path as team members. It is not a slot of one team: one Supervisor may serve several of its user's teams.
- **A binding of the pane to its Supervisor:** actor, owning user, pane id, pane PID and process start time, recorded at launch. Every attach and every write checks the live binding; a reused pane id after a restart is refused.
- **Working directory:** a writable checkout per Supervisor under the agent account, with GitHub access through the existing per-lease credential helper. No personal login.
- **Mail and the grant:** the Supervisor's Mail session and its grant token are bound to its pane, as team members' Mail sessions are bound to their slot. A token reaches the harness through a credential helper or a run-private file removed at stop, never an environment variable or argv, and expires; restarting the Supervisor rebinds.
- **Questions:** unlike unattended members, a Supervisor may ask its owner a question in its terminal. The Supervisor page and the TUI show **Waiting for input** when a known prompt signature appears (#1943 L4); nothing answers it automatically.
- **Duplicate runs:** one live Supervisor session per actor. Launch refuses while another is live, and while an external Supervisor for the same actor checked in recently unless the owner confirms they stopped it (#1943 L1).

## Decisions (Director, 2026-12-13)

1. **Approach A:** the Director works in the Supervisor's own terminal on every client. Agent Mail, remote-control apps and a chat view are rejected.
2. **The Supervisor runs in tmux** like a team member, owned by its user. The sandboxed runner moves to 5.0 or beyond.
3. **One Supervisor per team** (today's single binding). The usual case is co-founders sharing a factory, each directing their own teams with their own Supervisor. Co-directing a team is rare and emergency-like. Handover is the existing rebind.
4. **Separation between users stops at the factory's own paths** for now (see Known limits). The locked-down Supervisor in 5.0+ is the fix.
5. **GitHub:** a Supervisor uses the factory's GitHub identity, as today. Bounded GitHub tokens for Supervisors go with 5.0.
6. **Recovery actions:** managed Supervisors hold the scoped grant. This reverses the 2026-12-03 "observation and reporting only" decision (#1943 L5).
7. **Releases:** 4.6 makes Tizalia possible (web and TUI); 4.7 adds the phone terminal, Slack and the dependency graph. Installation, HTTPS, team kits and push instead of poll wait for 5.0. The three factories are installed by hand on a tailnet.

## Known limits (accepted for 4.6 and 4.7)

- **Shared agent account.** Every Supervisor and builder runs as the same OS user. A Supervisor's harness can run shell commands, so a determined user could, through their own Supervisor, send keys to builders' panes or another user's Supervisor, or read another Supervisor's run-private files while they exist. The factory's own terminal paths are strict; the shell is not. Accepted for factories shared by family and co-founders. Fix: the locked-down Supervisor (5.0+).
- **GitHub is not bounded.** With the factory's GitHub identity, a Supervisor can merge, edit issues and change labels directly. The evidence-checking recovery merge route is the supported path and is audited, but it is not a barrier. Fix: bounded GitHub tokens (5.0).

## The model

### A Supervisor belongs to a user

- An external actor used as a Supervisor gains an **owning user**. A user creates or claims their Supervisor actor; the bind route refuses to bind an actor whose owner is not a Director of the team (the admin's emergency key keeps today's behaviour).
- A user may have one Supervisor serving several of their teams (today's one-actor-many-teams model). A team has one Supervisor.
- **Creating an owned actor:** launching a Supervisor creates (or reuses) the user's own actor. An admin may assign an unowned actor to a user. Nobody can claim an actor that is owned or bound to another user's team.
- **Upgrade:** actors already bound to teams become owned by the first admin, so a single-user factory is unchanged.
- **External Supervisors** (run outside the factory, like today's) keep today's model: Mail, plus the operator key for the admin's own. The grant is issued only to Supervisor sessions the factory launched.
- **The factory Supervisor** is owned by the admin who binds it. It is the admin's delegate, stored as a factory-level binding (multi-user design, decision 4). It acts on a team only if that team has no Supervisor bound; escalations go to the team's Supervisor, else the factory Supervisor, else an operations finding.
- Losing the Director role on a team removes that team from the user's Supervisor at once (the binding is cleared and audited).
- Supervisor Mail to teams the user does not direct is refused (#1965).

### What a Supervisor may do: the scoped Supervisor grant

#1953, rebased on users (#1965):
- read-only API routes for everything today's Supervisor reads from the database (work items, Mail, exact-head acceptance, presets, slots, leases);
- a named allowlist of writes: work item disposition (split, end-stopped), retry, dispatch pause and resume, snapshot recompute, and a **recovery merge route that checks the evidence itself** (exact-head acceptance and green required checks) and records it;
- **the recovery merge refuses** while the review-hold label is on the PR or a Director approval is pending. It is allowed while autonomy is off or dispatch is paused, because that is when recovery is needed;
- **the factory Supervisor's grant** covers the team allowlist on teams without their own Supervisor. Admin-only factory actions (checkpoints, upgrades, settings) stay with admins;
- everything else stays Director-only: settings, roster, models, budget, campaign start and finish, releases, credentials.
- The grant is **short-lived**: the Supervisor's session fetches a token bound to its run (or pane) through a credential helper, like the per-lease GitHub tokens. Never an environment variable, a file outside the run, or a log.

This reverses the Director's 2026-12-03 decision that managed Supervisors observe only (#1943 L5): a managed Supervisor holds the grant.

### Connecting to your Supervisor

- **Who:** the Supervisor's owning user may **type**. Every Director of a team the Supervisor serves may **watch**. Signed-in admins may watch any Supervisor but not type into it. The emergency key keeps break-glass access (type and stop), audited as such.
- **The existing terminal paths** (`agent-bridge` and `cc-bridge` interactive tickets, and session delete) refuse Supervisor panes for everyone except the emergency key, so there is only one writer, through one transport.
- **One writer at a time.** A second writer is refused; typing is an explicit mode, as in the existing relay's mode message.
- **Confinement:** input reaches the Supervisor's terminal only. No tmux client, no key bindings, no session switching; a reused terminal identifier after a restart is refused (#2160's requirements, applied to the Supervisor).
- **Audit:** who attached, in which mode, to which Supervisor, when. Never the console contents.
- **Screenshots:** the web app can attach an image to the Supervisor's session (the existing bridge attachment path).
- **Launch, stop, reconnect, resume:** the owning user launches their Supervisor on the factory host (choosing checkout, harness and model from the factory's configured providers), reconnects to the same process, and resumes a verified harness session (#1943 L2: exact session id, no "latest" fallback).
- **Clients:** web (terminal view, now with typing for the owner), TUI (Supervisor screen gains Watch, Type, Launch, Stop, Reconnect; `Ctrl-]` detaches), phone (watch in 4.6; type in 4.7 through one narrow exception to C0: an interactive ticket for the user's own Supervisor only).

### Model account

A Supervisor uses the factory's configured harness logins and provider settings (Claude Code subscription, Claude Code on Bedrock, Codex), as team agents do. There is no per-user model login in 4.6.

### Slack bridge (v4.7)

- A Slack app in **Socket Mode** (an outbound connection; no public HTTPS, works on a tailnet). One channel per team.
- **In:** a message from the Slack user linked to the Supervisor's owner is pasted into that Supervisor's session through the same confined input path. Other Directors of the team read the channel but cannot write to the Supervisor. Images become session attachments. Anyone else is refused and nothing reaches the Supervisor.
- **Out:** the Supervisor answers with a factory tool ("reply to Directors"), and the factory posts it to the channel. The terminal stays the place for live output and interrupting.
- The Slack token is a secret: stored like other factory secrets, never in an environment, log or Mail. Slack text is untrusted input to the Supervisor.
- **Stopgap until then:** the Supervisor reads and posts to a Slack channel through a connector on a timer. Outside the factory's authority; acceptable for the first weeks.

## Releases

### v4.6: Tizalia-ready (web and TUI)

| # | Item | Issues | Depends on |
|---|---|---|---|
| 1 | Supervisor ownership: actors owned by users; bind checks the owner; role loss unbinds | #1965 (part) | — |
| 2 | The factory Supervisor binding and escalation fallback; Supervisor Mail limited to the user's teams | #1965 | 1 |
| 3 | The scoped Supervisor grant: read routes, allowlisted writes, evidence-checking recovery merge, short-lived per-session token | #1953, #1292 | 1 |
| 4 | Supervisor sessions in tmux: launch, stop, reconnect, resume by the owner; pane binding; writable checkout; Mail and grant bound to the pane | #1943 PR 3 (re-scoped from the runner to tmux) | 1, 3 |
| 5 | Confined interactive terminal for the Supervisor pane: owner types, Directors watch; audit; attachments | #2160 | 4 |
| 6 | Web: Supervisor page with launch and the terminal | — | 4, 5 |
| 7 | TUI: device-flow sign-in and session; Director views; Supervisor Watch/Type/Launch | #2307 | 5 |
| 8 | Phone: C0 (in flight), C2 QR (#2129), M17b–M19 read-only, watching the Supervisor | #2127, #2129 | C0 |
| — | Fillers: v4.5 follow-ups and cleanup (#2140, #2141, #2153, #2203, #2215, #2230, #2256, #2262, #1413, #1420, #1664–#1684, #1287, #1288, #1159, #1161) and the memory growth bug #2111 | | |

Items 1–5 are a security chain: each gets a removal probe per guard and review by both verifiers.

### v4.7

- Phone: type into your own Supervisor (the C0 exception) — Android milestone after M19.
- The Slack bridge (two items: app and user linking; in and out with attachments).
- The campaign dependency graph (#2142).
- Optional: a team's own GitHub identity (#1964); interactive terminals for Directors on their own team's builder panes (#2160 beyond the Supervisor).

### Later (5.0 or beyond)

- Supervisors in the sandboxed runner (#1958) instead of tmux: a dynamic user per run, with network policy, harness login and a live stream.
- Bounded GitHub tokens for Supervisors (GitHub App mode), so the recovery merge becomes a barrier.

## Tizalia readiness

Before Tizalia starts: v4.6 released; the factory installed by hand on its host with sign-in configured (GitHub OAuth App), both Directors signed in, a team created, each Director's Supervisor launched from the web or TUI and reachable over the tailnet; the Slack stopgap if wanted.

## Left to the builder

Schema for actor ownership and the factory Supervisor binding; the grant token format and lifetime; route and ticket names; the TUI key map; the web layout of the Supervisor page (a mockup first); how the phone exception is expressed in C0's guard.
