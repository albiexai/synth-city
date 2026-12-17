# Directors and their Supervisors: v4.6 and v4.7

**Status:** revision 4, approved by the Director 2026-12-14 (revision 4 adds decisions 13–14 from the plan simplification review). Reviewed by a builder check (answers in Decisions and Known limits) and by two independent reviews; their findings were checked against the code and are addressed in revisions 2 and 3 (decisions 8–12). Where this design and the multi-user factory design disagree (for example, the factory Supervisor running checkpoints or upgrades, or a Director binding the factory actor directly), this design supersedes it. Builds on [the multi-user factory design](2026-12-04-multi-user-factory-design.md) (steps 1–3 shipped in v4.5.0) and the [TUI Supervisor screen and launcher plan](../../plans/tui-supervisor-screen-and-launcher.md) (#1943).

## Intent

Three small factories are planned, each shared by two or three people:

| Factory | Host | People |
|---|---|---|
| Synth City | the Director's machine | the Director; later a second Director with their own teams, or co-directing |
| Tizalia (a rental platform for teachers) | a second machine | two Directors, one or more teams |
| A startup factory | a rented VPS | two founders |

Each person directs teams and works with **their own Supervisor** the way the Director works with theirs today: a full, interactive harness session (type, watch tools run, interrupt, paste a screenshot, approve or refuse). Tizalia goes first. It starts when a two-user rehearsal on v4.6's critical path passes, not on a date (decision 10).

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
- A Supervisor can do something its user cannot do through the factory.
- Access survives its revocation: a removed role, a removed user, a rebinding or a stopped Supervisor leaves a live connection, ticket or token working.
- The Supervisor's recovery credential is long-lived, in an environment variable, in a log, or readable by other users' agents after its session ends.
- Slack text reaches a Supervisor from anyone but its owner.

## Current state (origin/master, 2026-12-13)

- **Users and Directors (v4.5):** `FactoryUser`, `UserSession` (browser and device), `TeamDirector`; route authority for writes; reads require sign-in once configured.
- **Supervisor binding:** `PUT /agent-teams/presets/{id}/supervisor` binds an external actor with a compare-and-set on `supervisor_binding_version`. It does not check who owns the actor. External actors have no owning user, except per-browser-tab actors (`browser_user_id`).
- **Terminals:** tickets (`readonly`, `interactive`, `attachment`; single-use, 30 s) and a WebSocket relay that runs `tmux attach-session` on a PTY. Interactive tickets are admin-only on both bridges. The relay enforces read-only by dropping input; an interactive relay is a full tmux client (`docs/features/agent-bridge.md`). Pasting an attachment into a pane is a separate admin route that Mail sessions may also use (`route_authority.py`). Relays have no exclusive writer registration. The web app (`features/cc-bridge`) and the Go TUI agent picker both attach this way.
- **Admin-only today:** ending a stopped item, accepted-delivery (merge) actions, session delete, attachment paste, and reading a team's Supervisor binding (`read_authority.py`).
- **Merging:** accepted delivery merges only while autonomy is on, the scope is enabled and its merge policy is `auto` (`github_accepted_delivery_service.py`).
- **GitHub credential helper:** serves a token only to a current workspace lease, and only in GitHub App mode (otherwise 501 `app_auth_not_available`). A Supervisor has neither.
- **Operations health** sends its Supervisor notice only to teams with a Supervisor bound (`operations_health_service.py`); the finding itself is recorded either way.
- **Admins are not Directors.** A signed-in admin is a Director of a team only with a `TeamDirector` row; only the emergency key bypasses this (`api/v1/deps.py`). Team Director routes have no admin override ("admins add themselves first").
- **A team's last Director cannot be removed** (`last_team_director`), nor a user who is some team's last Director. A user is removed (`removed_at`); there is no disabled state.
- **Watching is a full tmux client too:** the read-only relay runs `attach-session` without `-r` and honours resize (`cc_bridge/pty_relay.py`).
- **Attachment tickets** are issued to any signed-in user for any target, and upload, list and delete are gated by that ticket alone; attachment rows are keyed by the target string (`agent_bridge/router.py`, `attachments.py`).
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
| Missing | user ownership, a confined input path (#2160), the scoped grant | network policy, harness login in the sandbox, a live input and output stream, a WebSocket relay, attachments |
| Isolation | shares the agent account with the builders (accepted by the multi-user trust model) | a dynamic user per run |

**How it runs:**
- **A Supervisor session per Supervisor actor**, in its own tmux session on the agent tmux server, started under the agent account through the same provider launch path as team members. It is not a slot of one team: one Supervisor may serve several of its user's teams.
- **A binding of the pane to its Supervisor:** actor, owning user, pane id, pane PID and process start time, recorded at launch. Every attach and every write checks the live binding; a reused pane id after a restart is refused.
- **Working directory:** a writable checkout per Supervisor under the agent account, with GitHub access through the factory's GitHub identity, as team agents in token mode have today (decision 5). The per-lease credential helper is not used: it needs a work item lease and App mode. No personal login.
- **Mail and the grant:** the Supervisor is identified **per request** by its pane, as `/agent-teams/git-credential` identifies a builder: a loopback connection whose calling process belongs to the Supervisor's recorded pane (PID, process start time and boot id). Its Mail and its scoped grant follow from that identity. There is no Supervisor token to store, pass or leak (decision 14).
- **Questions:** unlike unattended members, a Supervisor may ask its owner a question in its terminal. The Supervisor page and the TUI show **Waiting for input** when a known prompt signature appears (#1943 L4); nothing answers it automatically.
- **Duplicate runs:** one live Supervisor session per actor. Launch refuses while another is live, and while an external Supervisor for the same actor checked in recently unless the owner confirms they stopped it (#1943 L1).
- **Lifecycle guarantees** (#1943's launcher requirements, carried over to tmux):
  - **Launch exactly once:** a launch is a reservation committed before the tmux session starts; a retried or concurrent launch for the same actor finds the reservation and refuses.
  - **Crash cleanup:** a reservation whose pane is gone, or whose pane PID and start time no longer match, is released by the reconciler and audited; its pane identity stops working at once.
  - **Stop only what is proven:** stop and restart act on a pane only while its recorded PID and process start time still match. Otherwise they refuse and report.
  - **Two Supervisors at once:** a managed session and an external check-in for the same actor within the check-in window raise an operations finding; nothing is stopped automatically.
  - **Upgrades:** a factory upgrade or restart keeps Supervisor sessions running like team panes; after it, the reconciler re-verifies every binding before any attach or write is allowed.

## Decisions (Director, 2026-12-13)

1. **Approach A:** the Director works in the Supervisor's own terminal on every client. Agent Mail, remote-control apps and a chat view are rejected.
2. **The Supervisor runs in tmux** like a team member, owned by its user. The sandboxed runner moves to 5.0 or beyond.
3. **One Supervisor per team** (today's single binding). The usual case is co-founders sharing a factory, each directing their own teams with their own Supervisor. Co-directing a team is rare and emergency-like. Handover is the existing rebind.
4. **Separation between users stops at the factory's own paths** for now (see Known limits). The locked-down Supervisor in 5.0+ is the fix.
5. **GitHub:** a Supervisor uses the factory's GitHub identity, as today. Bounded GitHub tokens for Supervisors go with 5.0.
6. **Recovery actions:** managed Supervisors hold the scoped grant. This reverses the 2026-12-03 "observation and reporting only" decision (#1943 L5).
7. **Releases:** 4.6 makes Tizalia possible (web and TUI); 4.7 adds the phone terminal, Slack and the dependency graph. Installation, HTTPS, team kits and push instead of poll wait for 5.0. The three factories are installed by hand on a tailnet.

Revision 2 (Director, 2026-12-14, after the independent review):

8. **A Supervisor never exceeds its user.** Directors gain, on teams they direct, the recovery actions that are admin-only today: ending a stopped item and the recovery merge (retry, dispatch pause and snapshot recompute are Director actions already). The Supervisor's grant is then a subset of its user's authority, checked action by action (the authority matrix below).
9. **The emergency key is for humans only.** No Supervisor holds it on a factory with more than one user. External Supervisors keep Mail; recovery actions go through a factory-launched Supervisor's grant. Synth City's current external Supervisor keeps working as today until its admin launches a managed Supervisor, and must stop using the key before a second user joins.
10. **Spike first, then a narrower critical path.** A short spike proves the confined terminal before item 5 is planned. The 4.6 critical path is items 1–7 below; the phone and the fillers run beside it. Tizalia starts when a two-user rehearsal on that path passes.

Revision 3 (Director, 2026-12-14, after the second review):

11. **The factory Supervisor acts only on teams its admin directs** (and that have no Supervisor of their own). An admin who wants it to cover a team adds themselves as that team's Director first, as today's routes already expect. Admins gain no new authority.
12. **On teams that merge by hand** (`merge_policy = human`), the recovery merge is the Director's only. A Supervisor's recovery merge there is refused.

Revision 4 (Director, 2026-12-14, after the plan simplification review):

13. **The recovery merge checks the merge commit's parents only.** GitHub's merge API merges the exact accepted head and cannot add edits, so a full tree comparison would only re-check GitHub. The route records the merge commit and checks that its second parent is the accepted head.
14. **No grant token.** A Supervisor's calls are identified per request by its pane (loopback plus the calling process's pane identity, re-checked on every request), as git credentials are today. Stopping, losing or replacing the pane ends its authority at once.

## Known limits (accepted for 4.6 and 4.7)

- **Shared agent account.** Every Supervisor and builder runs as the same OS user. A Supervisor's harness can run shell commands, so a determined user could, through their own Supervisor, send keys to builders' panes or another user's Supervisor, or read another Supervisor's run-private files while they exist. The factory's own terminal paths are strict; the shell is not. Accepted for factories shared by family and co-founders. Fix: the locked-down Supervisor (5.0+).
- **Pane identity covers the whole pane.** Any process running under the Supervisor's pane acts as the Supervisor (decision 14). Browser requests, forwarding proxies and non-loopback hosts are refused, but a forwarder the Supervisor starts that strips forwarding headers would pass on what it receives. This is the same boundary as a token the pane could fetch.
- **GitHub is not bounded.** With the factory's GitHub identity, a Supervisor can merge, edit issues and change labels directly. The evidence-checking recovery merge route is the supported path and is audited, but it is not a barrier. Fix: bounded GitHub tokens (5.0).

## The model

### A Supervisor belongs to a user

- An external actor used as a Supervisor gains an **owning user**. A user creates or claims their Supervisor actor; the bind route refuses to bind an actor whose owner is not a Director of the team (the admin's emergency key keeps today's behaviour).
- A user may have one Supervisor serving several of their teams (today's one-actor-many-teams model). A team has one Supervisor.
- **Creating an owned actor:** launching a Supervisor creates (or reuses) the user's own actor. An admin may assign an unowned actor to a user. Nobody can claim an actor that is owned or bound to another user's team.
- **Upgrade:** ownership is assigned only where it is unambiguous. On a factory with one user, bound actors become that user's. Otherwise an actor bound only to teams whose Directors are exactly one user becomes that user's. Every other bound actor stays unowned and keeps working as an external Supervisor (Mail only, no grant), and the Supervisor page lists it for an admin to assign. Nothing is assigned to the first admin by default.
- **External Supervisors** (run outside the factory, like today's) keep Mail. The grant is issued only to Supervisor sessions the factory launched, and the emergency key is for humans only (decision 9).
- **The factory Supervisor** is owned by the admin who binds it. It is the admin's delegate, stored as a factory-level binding (multi-user design, decision 4) and written as an ordinary binding, marked as the factory's, onto each uncovered team its admin directs; it is re-synced whenever bindings, Directors or the admin's role change. It acts on a team only if that team has no Supervisor bound **and its admin is a Director of that team** (decision 11). One rule, **the effective Supervisor of a team** (the team's own; else the factory Supervisor if its admin directs the team; else none), is used everywhere: escalations, the Supervisor inbox and threads, sends, the operations-health notice, the grant's checks, Mail shim reads (`read_authority.py`), and the other sites that read `supervisor_actor_id` today (`github_verification_service.py`, `agent_activity_service.py`, `opencode_input_wait.py`, `installation/checks/scopes.py`); the builder lists every such site in item 2. With none, escalations become an operations finding.
- **Supervisor Mail authority stays per actor**, not per Mail session: a Mail session carries one `team_preset_id`, while a Supervisor serves several teams.
- **Revocation is immediate.** These events end access at once, including live terminal connections, unused tickets and Slack links, and each is audited:
  - the user loses the Director role on a team: that team leaves their Supervisor (the binding is cleared), and their watch connections to Supervisors of that team close;
  - the user is removed: their Supervisor is stopped and unbound everywhere (removal of a team's last Director stays refused, as today);
  - the user signs out, or their browser or device session is revoked or expires: every connection opened with that session closes;
  - an admin is demoted to member: their admin watch connections close, and their factory Supervisor loses any team they do not direct;
  - a team is rebound to another Supervisor: watchers who could see the old Supervisor only through that team are disconnected;
  - a Supervisor actor's credential is revoked: its pane identity no longer acts for it;
  - a Supervisor is stopped or its pane binding fails verification: its pane identity stops working.
  **Mechanism:** every terminal connection and ticket records the user and session that opened it (admin tickets included; today they carry no user). A per-connection registry lets each trigger close the affected connections. Every attach, write and grant call also re-checks the live binding, role and session.
- Supervisor Mail to teams the user does not direct is refused (#1965).

### What a Supervisor may do: the scoped Supervisor grant

#1953, rebased on users (#1965):
- read-only API routes for everything today's Supervisor reads from the database (work items, Mail, exact-head acceptance, presets, slots, leases);
- a named allowlist of writes: end-stopped (the factory-maintenance route `POST /agent-teams/presets/{preset_id}/work-items/{item_id}/end-stopped`, admin-only today), the work item disposition `PUT` (already Director or agent), retry, dispatch pause and resume, snapshot recompute, and a **recovery merge route that checks the evidence itself** (exact-head acceptance and green required checks) and records it;
- **the factory Supervisor's grant** covers the team allowlist on teams without their own Supervisor that its admin directs (decision 11). Admin-only factory actions (checkpoints, upgrades, settings) stay with admins;
- everything else stays Director-only: settings, roster, models, budget, campaign start and finish, releases, credentials.
- **No token:** the grant attaches to the Supervisor's pane identity, checked on every request (decision 14). Nothing to put in an environment variable, a file or a log.

**The recovery merge and accepted delivery.** The recovery merge is a new route that reuses accepted delivery's checks (`github_accepted_delivery_service.py`) and drops exactly two of them. Every check is listed; anything not listed as dropped is kept.

| Check (accepted delivery today) | Recovery merge |
|---|---|
| No factory operator hold (`operator_hold`) | kept |
| Item eligible: `escalated`, implementation phase, code issue, PR and dispatch refs present, handoff none or accepted | kept (the eligible states) |
| Autonomy on | **dropped**: recovery is needed when it is off |
| Scope enabled | kept |
| Merge policy `auto` | **dropped** for Directors; for a Supervisor, policy `human` is refused (decision 12) |
| No observation pause waiting or paused | kept |
| No pending Director approval | kept |
| Approval gate passes | kept |
| Auto-merge cap not reached | kept, and a recovery merge counts against it |
| Exact-head acceptance recorded | kept |
| Required checks non-empty, GitHub Actions only, green at that head | kept |
| Not draft, `mergeable_state` not `blocked`, review-hold label absent | kept |
| Initial-path hold clear | kept |
| Context unchanged, rechecked under the item lock before merging | kept |
| Dispatch not paused | not checked by either |

**After the merge** (new; accepted delivery does not do it): the route checks that the merge commit's second parent is the accepted head and records the merge commit with the evidence (decision 13).

**Authority matrix.** A Supervisor's grant call is allowed only if the action is in this table and its user could do it on that team. Every row gets a test that a Supervisor of a user without the authority is refused.

| Action | Admin | Director (own teams) | Member | Supervisor (grant) |
|---|---|---|---|---|
| Reads listed above | all teams | own teams | own teams | its user's teams |
| Watch a Supervisor | any | if they direct every team it serves | no | — |
| Read the team's Supervisor binding and status | yes | yes (new) | no | yes |
| End-stopped (supersedes pending approvals) | yes | **yes (new)** | no | yes |
| Retry | yes | yes | no | yes |
| Dispatch pause and resume | yes | yes | no | yes |
| Snapshot recompute | yes | yes | no | yes |
| Recovery merge | on teams they direct | **yes (new)** | no | yes, except on `human` merge-policy teams |
| Attachment ticket, upload, list, delete, paste on a Supervisor pane | owner only | own Supervisor only (new) | no | no (a Mail session may not paste into a Supervisor pane) |
| Settings, roster, models, budget, campaigns, releases, credentials | yes | as today | no | no |
| Checkpoints, upgrades, factory settings | yes | no | no | no |

Admins are not Directors of teams they do not direct (current state), so the Admin column's team actions (end-stopped, retry, pause, recompute, recovery merge) apply only on teams where the admin has added themselves as Director, except end-stopped and accepted delivery, which stay available to admins as factory-maintenance routes. The builder confirms both columns against today's route authority; a "yes" that is admin-only today is a change this design makes (decision 8) and gets its own route-authority test.

This reverses the Director's 2026-12-03 decision that managed Supervisors observe only (#1943 L5): a managed Supervisor holds the grant.

### Connecting to your Supervisor

- **Who:** the Supervisor's owning user may **type**. A Director may **watch** only if they direct every team the Supervisor serves, since the terminal shows all of them. Signed-in admins may watch any Supervisor but not type into it. A human holding the emergency key keeps break-glass access (type and stop), audited as such.
- **The existing terminal paths** (`agent-bridge` and `cc-bridge` read-only and interactive tickets, attachment tickets, upload, list, delete and paste, and session delete) refuse Supervisor panes for everyone except the emergency key. Supervisor attachments are keyed by the pane binding, not the target string, so a reused target name inherits nothing.
- **One writer at a time, across every input path.** A single writer reservation per Supervisor pane, taken atomically, covers the confined terminal, attachment paste, the Slack bridge (4.7) and emergency-key access. Any input from a path that does not hold the reservation is refused. Typing is an explicit mode, as in the existing relay's mode message; the reservation is released on detach, disconnect, revocation or a timeout without heartbeats.
- **Confinement:** input reaches the Supervisor's terminal only. No tmux client, no key bindings, no session switching; a reused terminal identifier after a restart is refused (#2160's requirements, applied to the Supervisor). Today's interactive relay is a full tmux client, so this is new engineering: **a spike proves the transport first** (decision 10). Candidates: a relay that reads the pane with `pipe-pane` or `capture-pane` and writes with `send-keys -l` to the bound pane id only, or a control-mode client restricted to that pane. **Watching uses the same confined transport**, and a watcher's terminal size never changes the Supervisor's. The spike passes when no key sequence typed through it reaches another pane, window or session, or tmux's command prompt, and when a watcher resizing their window leaves the pane's size unchanged.
- **Audit:** who attached, in which mode, to which Supervisor, when. Never the console contents.
- **Screenshots:** the web app can attach an image to the Supervisor's session (the existing bridge attachment path).
- **Launch, stop, reconnect, resume:** the owning user launches their Supervisor on the factory host (choosing checkout, harness and model from the factory's configured providers), reconnects to the same process, and resumes a verified harness session (#1943 L2: exact session id, no "latest" fallback).
- **Clients:** web (terminal view, now with typing for the owner), TUI (Supervisor screen gains Watch, Type, Launch, Stop, Reconnect; `Ctrl-]` detaches), phone (watch in 4.6; type in 4.7 through one narrow exception to C0: an interactive ticket for the user's own Supervisor only).
- **TUI sign-in:** every TUI read and write is authenticated with the user's device session (#2307); the operator token is no longer the TUI's only credential.
- **Phone transport:** Android release builds refuse plain HTTP, so the phone reaches the factory over HTTPS using the tailnet's own certificates, as this factory's web UI already does. No public HTTPS (5.0).

### Model account

A Supervisor uses the factory's configured harness logins and provider settings (Claude Code subscription, Claude Code on Bedrock, Codex), as team agents do. There is no per-user model login in 4.6.

### Slack bridge (v4.7)

- A Slack app in **Socket Mode** (an outbound connection; no public HTTPS, works on a tailnet). One channel per team.
- **Linking:** a signed-in user links their Slack user id from the factory (a one-time code posted from Slack); unlinking and user removal revoke it at once.
- **In:** a message from the Slack user linked to the Supervisor's owner is pasted into that Supervisor's session through the same confined input path, holding the writer reservation for the paste. If someone holds it, the message waits and the channel says so. Slack event ids are recorded, so a redelivered event is not pasted twice. Other Directors of the team read the channel but cannot write to the Supervisor. Images become session attachments. Anyone else is refused and nothing reaches the Supervisor. The detailed design of linking, delivery and retries goes in the 4.7 plan.
- **Out:** the Supervisor answers with a factory tool ("reply to Directors"), and the factory posts it to the channel. The terminal stays the place for live output and interrupting.
- The Slack token is a secret: stored like other factory secrets, never in an environment, log or Mail. Slack text is untrusted input to the Supervisor.
- **Stopgap until then:** the Supervisor reads and posts to a Slack channel through a connector on a timer. Outside the factory's authority, and it cannot guarantee owner-only input: the Supervisor must act only on messages from its owner's Slack user and treat everything else as untrusted. Acceptable for the first weeks.

## Releases

### v4.6: Tizalia-ready (web and TUI)

| # | Item | Issues | Depends on |
|---|---|---|---|
| 0 | **Spike** (throwaway): a confined pane transport for typing and watching; passes when no key sequence escapes the bound pane and a watcher cannot resize it | — | — |
| 1 | Supervisor ownership: actors owned by users; bind checks the owner; safe upgrade assignment; immediate revocation with the per-connection registry | #1965 (part) | — |
| 2 | The effective Supervisor rule (factory Supervisor fallback where its admin directs) at every site that reads the team's Supervisor; Supervisor Mail limited to the user's teams | #1965 | 1 |
| 3 | Directors' recovery authority on own teams (decision 8) and the scoped Supervisor grant: authority matrix, read routes, allowlisted writes, recovery merge, per-request pane identity | #1953, #1292 | 1 |
| 4 | Supervisor sessions in tmux: launch, stop, reconnect, resume by the owner; pane binding; lifecycle guarantees; writable checkout; Mail and grant bound to the pane | #1943 PR 3 (re-scoped from the runner to tmux) | 1, 3 |
| 5 | Confined interactive terminal for the Supervisor pane, built on the spike: owner types, Directors watch; one writer reservation across all input paths; audit; attachments | #2160 | 0, 4 |
| 6 | Web: Supervisor page with launch and the terminal | — | 4, 5 |
| 7 | TUI: device-flow sign-in, authenticated reads; Director views; Supervisor Watch/Type/Launch | #2307 | 5 |
| 8 | Beside the critical path — Phone: C0 (in flight), C2 QR (#2129), M17b–M19 read-only, watching the Supervisor over tailnet HTTPS | #2127, #2129 | C0 |
| — | Beside the critical path — Fillers: v4.5 follow-ups and cleanup (#2140, #2141, #2153, #2203, #2215, #2230, #2256, #2262, #1413, #1420, #1664–#1684, #1287, #1288, #1159, #1161) and the memory growth bug #2111 | | |

Items 1–5 are a security chain: each gets a removal probe per guard and review by both verifiers. Builders take the phone and fillers only when no critical-path item is ready.

**Two-user rehearsal** (the gate for Tizalia), on a test factory with Directors A (an admin) and B (a member), teams TA and TB with a Supervisor each, and a third team TC co-directed by both with no Supervisor of its own:
- each launches, watches and types into their own Supervisor from the web and the TUI, and is refused on the other's;
- A's Supervisor is also bound as the factory Supervisor: it is TC's effective Supervisor (A directs TC). B cannot watch it, since it also serves TA, which B does not direct; B cannot type into it;
- the old bridge paths (read-only and interactive tickets, attachment ticket, paste, session delete) are refused on both Supervisor panes;
- each Supervisor's grant works on its user's team and is refused on the other's; a member's Supervisor is refused every write;
- B signs out of the TUI while typing: the connection closes at once;
- A is added as a second Director of TB, then removed: A's watch connection to B's Supervisor closes and nothing else changes; B (TB's last Director) cannot be removed;
- a second launch of the same Supervisor is refused; a factory restart leaves both running and re-verified;
- a recovery merge with autonomy off succeeds with evidence and a verified tree; it is refused under the review hold, under the operator hold, at a head other than the accepted one, and for a Supervisor on a `human` merge-policy team;
- no Supervisor credential appears in any process environment or command line (checked with `/proc/<pid>/environ` and `cmdline`), and the agent account cannot read the emergency key;
- a single-user factory upgraded to this release behaves as before until its admin launches a Supervisor.

### v4.7

- Phone: type into your own Supervisor (the C0 exception) — Android milestone after M19.
- The Slack bridge (two items: app and user linking; in and out with attachments).
- The campaign dependency graph (#2142).
- Optional: a team's own GitHub identity (#1964); interactive terminals for Directors on their own team's builder panes (#2160 beyond the Supervisor).

### Later (5.0 or beyond)

- Supervisors in the sandboxed runner (#1958) instead of tmux: a dynamic user per run, with network policy, harness login and a live stream.
- Bounded GitHub tokens for Supervisors (GitHub App mode), so the recovery merge becomes a barrier.

## Tizalia readiness

Before Tizalia starts: the two-user rehearsal passed; v4.6 released; the factory installed with separate system accounts for the factory and the agents, so the agent account cannot read the emergency key or the factory's secrets (Synth City already runs this way); the factory installed by hand on its host with sign-in configured (GitHub OAuth App), both Directors signed in, a team created, each Director's Supervisor launched from the web or TUI and reachable over the tailnet; the Slack stopgap if wanted.

## Left to the builder

Schema for actor ownership and the factory Supervisor binding; the writer reservation's timeout; route and ticket names; the TUI key map; the web layout of the Supervisor page (a mockup first); how the phone exception is expressed in C0's guard; which confined transport, chosen by the spike.
