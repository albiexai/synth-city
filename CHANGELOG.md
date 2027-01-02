# Changelog

All notable changes to Albiex Synth City will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Host limits: admins can set and test a secret HTTPS sign of life that runs every five minutes while the controller's enabled periodic loops complete. ([#3460](https://github.com/albiexai/synth-city/issues/3460))

## [4.7.1] - 2027-01-02

Set up a repository, a team and a Supervisor in one step. This release is for **Quick start** installations; in Dedicated mode, use **Add a repository** as before. The database does not change.

### Set up in one step

- **`synth-city setup`.** Run it on the factory's computer. It asks for the repository and for Claude Code or Codex, checks the sign-ins and the access, and shows the plan. After your `yes` it clones the repository, creates the two labels, makes the team (a Leader, one to four builders and a reviewer) and starts your Supervisor. Then it asks if it may start the agents. Automatic work stays off until you turn it on in **Teams → Autonomy**. With `--dry-run` you only see the plan. See [Quick start](https://github.com/albiexai/synth-city/blob/v4.7.1/docs/guide/quick-start.md). ([#3771](https://github.com/albiexai/synth-city/issues/3771), [#3779](https://github.com/albiexai/synth-city/issues/3779))
- **If it stops halfway, run it again.** It uses only what it made itself, and it makes nothing twice.
- **Your Supervisor can propose the next one.** Ask it, in the terminal or in Slack, to add a repository. It prepares a proposal. You see the plan and approve it on the **Supervisor** page or in `synth`; a chat answer never approves a setup. The same Supervisor then serves the new team too. A proposal is open for 30 minutes. See the [Supervisor guide](https://github.com/albiexai/synth-city/blob/v4.7.1/docs/guide/supervisor-guide.md). ([#3780](https://github.com/albiexai/synth-city/issues/3780), [#3781](https://github.com/albiexai/synth-city/issues/3781), [#3782](https://github.com/albiexai/synth-city/issues/3782))
- **`SETUP_CHECKOUT_ROOT`** sets the folder for new clones. The default is `~/synth-city-repositories`.

### Fixed

- The Installation page said that a working Codex sign-in had expired. ([#3805](https://github.com/albiexai/synth-city/issues/3805))

### Upgrade

From 4.7.0: stop the factory, get the new version, run `./scripts/install.sh`, and start it. Upgrade `synth` too: an older one does not show proposals.

## [4.7.0] - 2026-12-31

You can now talk to your Supervisor from Slack, and control it from your phone. GitHub's "blocked by" links decide when an issue may start. Every person signs in, and the first sign-in needs no GitHub account and no key: the factory's own computer shows a link.

**Read [Upgrading to v4.7](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/guide/upgrades-and-backups.md#upgrading-to-v47) before you upgrade.** This release changes what a factory needs. In short:

1. Finish the work, then stop and back up the factory, as the [upgrade procedure](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/guide/upgrades-and-backups.md#the-upgrade-procedure) says.
2. Install v4.7, but do not start it. Run `bash scripts/synth-city upgrade-check` and `bash scripts/synth-city dependencies before-upgrade` on the stopped database. Go on only when `upgrade-check` ends with code 0.
3. Start v4.7 and sign in. Start each Supervisor fresh, so that it knows the chat rules.

### Security: update if you use `--host`

- **Vite.** Earlier versions of the development server let anyone who could reach it over the network run code on your computer. This concerns `./scripts/dev.sh --host`. The upgrade procedure installs the corrected version. ([#3388](https://github.com/albiexai/synth-city/issues/3388))
- **certifi.** The backend no longer trusts a compromised root certificate. ([#3388](https://github.com/albiexai/synth-city/issues/3388))

### Breaking changes

- **Sign-in is always required.** A protected request without a credential gets `401 signin_required`. The short health answer and the sign-in pages stay public. `SIGNIN_REQUIRED` and `MAIL_CAPABILITY_TOKENS_REQUIRED` do nothing any more; you can remove both lines. ([#2666](https://github.com/albiexai/synth-city/issues/2666), [#2670](https://github.com/albiexai/synth-city/issues/2670), [#2671](https://github.com/albiexai/synth-city/issues/2671))
- **The emergency key (`OPERATOR_TOKEN`) is optional.** ([#2670](https://github.com/albiexai/synth-city/issues/2670))
- **Agent Mail is for agents that a team launched,** and an agent always needs its Mail token. An outside tool gets its own token on **Agent Mail → External actors**. ([#2668](https://github.com/albiexai/synth-city/issues/2668), [#2671](https://github.com/albiexai/synth-city/issues/2671))
- **"Blocked by" links hold work.** An issue starts only when its blockers are done. The check before the upgrade shows what will be held. ([#3174](https://github.com/albiexai/synth-city/issues/3174))
- **A team without area labels now gets work.** When no builder has an area label or an expertise text, any builder can take an issue with the ready label. Verifiers, coordinators and the Leader do not. ([#3503](https://github.com/albiexai/synth-city/issues/3503))
- **A new Supervisor works without asking by default.** To keep the questions in the terminal, set `SUPERVISOR_PERMISSION_MODES=ask`. ([#2728](https://github.com/albiexai/synth-city/issues/2728))
- **`GET /health` answers only `{"status": "running"}`.** The details are in `GET /api/v1/health`, for signed-in people. ([#2670](https://github.com/albiexai/synth-city/issues/2670))
- **A write with an unusable Mail token is refused.** ([#1292](https://github.com/albiexai/synth-city/issues/1292))
- **Upgrade `synth` together with the factory.**

### Talk to your Supervisor

- **Slack.** Link a private chat with your factory's own Slack app by a one-time code. Write to your Supervisor there, get its answers, and let it write to you first. Chat is off until an admin sets it up. It needs tmux 3.7 or newer. See [Connect Slack](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/guide/connect-slack.md). ([#3373](https://github.com/albiexai/synth-city/issues/3373), [#2765](https://github.com/albiexai/synth-city/issues/2765))
- **Images, PDF and text files in the chat.** You and your Supervisor can send up to 5 with a message or a reply, 10 MB each and 20 MB together for a reply: a screenshot, a report or a log. The Supervisor treats a file as information, unless your message asks it to follow the file. A file is never a "yes". The Slack app needs `files:read` and `files:write`. See [Images and files](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/features/supervisor-chat.md#images-and-files).
- **Eyes on your message** show that the Supervisor has it. They go away with its first answer. The Slack app needs the permission `reactions:write` for this. ([#3513](https://github.com/albiexai/synth-city/issues/3513))
- **A typed "yes" for reserved actions.** The Supervisor asks with the exact action. Answer within 10 minutes. Your yes counts once, and not after another message or a restart. ([#2755](https://github.com/albiexai/synth-city/issues/2755), [#2758](https://github.com/albiexai/synth-city/issues/2758))
- **Permission modes.** Choose "Work without asking", "Ask in the terminal" or, if an admin allows it, "Full access". ([#2726](https://github.com/albiexai/synth-city/issues/2726), [#2727](https://github.com/albiexai/synth-city/issues/2727), [#2728](https://github.com/albiexai/synth-city/issues/2728))
- **A lost or failed Supervisor can be restarted** with its settings, once the factory has proved that the old process is gone. ([#2729](https://github.com/albiexai/synth-city/issues/2729))
- **The factory normally keeps chat records for 30 days.** The admin's activity view shows when messages were sent, not their text. Text can stay visible in the terminal's history, the harness's files, Slack and backups. See [Who can read a conversation](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/features/supervisor-chat.md#who-can-read-a-conversation). ([#2756](https://github.com/albiexai/synth-city/issues/2756))

### Phone and terminal client

- **Android:** watch, type to, launch, stop and restart your own Supervisor. The app asks for this permission when you sign in; phones that are signed in already stay read-only until then. ([#2731](https://github.com/albiexai/synth-city/issues/2731), [#3320](https://github.com/albiexai/synth-city/issues/3320), [#2737](https://github.com/albiexai/synth-city/issues/2737), [#2738](https://github.com/albiexai/synth-city/issues/2738))
- **`synth`:** a new campaign page with tabs, panes and rows that open the item, the issue, the pull request or the agent; a finish day; the longest chain. A one-time code signs you in on the factory's own computer. ([#2645](https://github.com/albiexai/synth-city/issues/2645), [#2867](https://github.com/albiexai/synth-city/issues/2867), [#2868](https://github.com/albiexai/synth-city/issues/2868), [#2883](https://github.com/albiexai/synth-city/issues/2883), [#2884](https://github.com/albiexai/synth-city/issues/2884), [#2947](https://github.com/albiexai/synth-city/issues/2947), [#2948](https://github.com/albiexai/synth-city/issues/2948))

### Dependencies and campaigns

- **The Work page and the Overview say why work waits,** with links to the blockers and what someone must do. ([#2710](https://github.com/albiexai/synth-city/issues/2710))
- **Chain view:** who waits for whom in a campaign, and the longest chain that is left. ([#2714](https://github.com/albiexai/synth-city/issues/2714))
- **Campaign counts are exact.** They come from the last complete GitHub reading, so a restart or a GitHub outage does not change them, and an old reading shows its time. ([#2916](https://github.com/albiexai/synth-city/issues/2916))
- **Before you go back to 4.6,** `synth-city dependencies before-downgrade` lists the dependency work that is left. It is one step only: follow [Going back from v4.7 to v4.6.1](https://github.com/albiexai/synth-city/blob/v4.7.0/docs/guide/upgrades-and-backups.md#going-back-from-v47-to-v461), also when you never used the chat. ([#2717](https://github.com/albiexai/synth-city/issues/2717))

### Setup and sign-in

- **First start without an account:** `./scripts/dev.sh` and `synth-city sign-in` print a one-time link for the factory's own computer. ([#2638](https://github.com/albiexai/synth-city/issues/2638), [#2646](https://github.com/albiexai/synth-city/issues/2646))
- **Setup of a repository:** it checks whether your token can read the checks of a private repository, and you can come back to the step that starts the agents and switches on the factory. The guide says which token a private repository needs. ([#3499](https://github.com/albiexai/synth-city/issues/3499), [#3504](https://github.com/albiexai/synth-city/issues/3504), [#3505](https://github.com/albiexai/synth-city/issues/3505))
- **Keep me signed in**, **Sign out everywhere**, and linking a GitHub account later. ([#2644](https://github.com/albiexai/synth-city/issues/2644), [#2921](https://github.com/albiexai/synth-city/issues/2921))

### Fixed

- A quick start installation can start a Supervisor. Before, only a Dedicated installation could. ([#3547](https://github.com/albiexai/synth-city/issues/3547))
- A Supervisor that you start with "Ask in the terminal" sends its permission questions to you, and no longer lets the harness answer them by itself. Actions that your settings already allow still run without a question. ([#3548](https://github.com/albiexai/synth-city/issues/3548))
- Dispatch no longer stops when the computer's clock jumps, and a dispatch round can no longer hang. ([#3046](https://github.com/albiexai/synth-city/issues/3046), [#3185](https://github.com/albiexai/synth-city/issues/3185))
- A slow poll no longer replaces a newer decision about a work item, and no longer blocks the database while a check fails. ([#3136](https://github.com/albiexai/synth-city/issues/3136), [#3147](https://github.com/albiexai/synth-city/issues/3147), [#3166](https://github.com/albiexai/synth-city/issues/3166), [#3266](https://github.com/albiexai/synth-city/issues/3266))
- An agent wake that stayed in the input line, or was held back by the cooldown, is no longer lost. ([#2725](https://github.com/albiexai/synth-city/issues/2725), [#3192](https://github.com/albiexai/synth-city/issues/3192))
- The factory presses Enter for a wake only when the input line of the agent holds its own text. A draft, a shell line or an open question of a person is left alone. With Codex, a wake no longer stays unsent in the input line. When a wake cannot be sent for a long time, the Leader and the Supervisor are told. ([#3502](https://github.com/albiexai/synth-city/issues/3502), [#3518](https://github.com/albiexai/synth-city/issues/3518))
- An agent that uses the wrong link for a review verdict is told which link it needs. ([#3520](https://github.com/albiexai/synth-city/issues/3520))
- The installation checks no longer slow the controller down for about a minute every ten minutes in a factory with several large work folders. ([#3522](https://github.com/albiexai/synth-city/issues/3522))
- The effort limit no longer counts time in which an owner waits for a decision. ([#2623](https://github.com/albiexai/synth-city/issues/2623))
- Typed text in the Supervisor's web terminal appears on the input line. ([#3385](https://github.com/albiexai/synth-city/issues/3385))
- On a factory with separate users for the controller and the agents, the stop of the last Supervisor finishes, and a Supervisor can use git in its own folder. Install the `agent-config` helper files of this release for the second one. ([#3570](https://github.com/albiexai/synth-city/issues/3570), [#3571](https://github.com/albiexai/synth-city/issues/3571), [#3575](https://github.com/albiexai/synth-city/issues/3575))
- PostgreSQL: several errors in check-ins, approvals, recovery and merges are corrected. It stays an option that we test less than SQLite.
- A repository that was renamed on GitHub keeps its counts and can take its new name in the settings.

### Smaller changes

- **The Android factory list says "Needs attention".** The chip shows the factory's attention count, not your own Inbox, so it now uses the words of the Overview tile. [#2988](https://github.com/albiexai/synth-city/issues/2988)
- **The administrator's scripts work now that sign-in is required.** `productctl`, the factory supervisors and the check scripts say when the operator key is missing, and `productctl sign-in` shows a sign-in link. The check scripts take the key from `--operator-token-file` (mode 600); `attempt-recovery-preflight.sh` no longer reads `SYNTH_CITY_OPERATOR_TOKEN`. [#2975](https://github.com/albiexai/synth-city/issues/2975)
- **Providers shows the Claude Code version that an agent launch starts.** On a dedicated factory, the version and path for the agent user come from the first copy on the launch `PATH` that this user can run. A note names a different copy in that user's home. When the factory cannot determine the copy, the page says that the version is unknown. [#2876](https://github.com/albiexai/synth-city/issues/2876)
- **The workboard's sign-in panel takes a local code too.** `I` shows the ways that work from this address, and GitHub waits for your choice. The code shows as dots and takes paste. Ctrl+C at the `synth sign in` code prompt now always leaves the terminal as it was. [#2899](https://github.com/albiexai/synth-city/issues/2899)
- **The terminal client says when the factory refuses a bridge terminal.** A refused terminal closed without a message. It now shows "The factory refused this terminal. Open it again." This also applies when access ends during a session. [#2957](https://github.com/albiexai/synth-city/issues/2957)
- **A campaign's selected label now works in any capitals.** With `label:launch`, a reading no longer fails when GitHub's label is `Launch`. [#2946](https://github.com/albiexai/synth-city/issues/2946)
- **A refused terminal says why.** An unusable ticket on a bridge terminal, and ended access or a page of another origin on the Supervisor terminal, now close with their code and reason. A browser saw only a dropped connection. [#2872](https://github.com/albiexai/synth-city/issues/2872)
- **A campaign's excluded label now matches in any capitals.** With `-label:hold`, an issue labelled `Hold` is no longer counted, as GitHub ignores the case of a label name. [#2919](https://github.com/albiexai/synth-city/issues/2919)
- **Finalizing a merged item that has no pull request is refused cleanly.** The operator and Leader requests answer `finalize_merged_pr_required` instead of an internal error, read nothing from GitHub and keep no operation id. [#2889](https://github.com/albiexai/synth-city/issues/2889)
- **Installation checks work with a `0710` agent home.** On a dedicated factory, the harness checks no longer report `unknown` when the controller can traverse the agent user's home but cannot list it. Operations health is no longer `degraded` for that reason alone. [#2613](https://github.com/albiexai/synth-city/issues/2613)
- **A new team no longer looks unsaved while the Teams page is still loading.** The dialog closes, the new team stays in the list, and a second click can no longer create it twice. [#2904](https://github.com/albiexai/synth-city/issues/2904)
- **Ending a person's access no longer fails on PostgreSQL when that person sends another request.** Sign out everywhere, removing a user and undoing a claim could deadlock with other changes. A user or Director change or a new team that waited is refused if the caller's access or right ended meanwhile. [#2885](https://github.com/albiexai/synth-city/issues/2885)

### Known limits

- Chat works with Slack, in a private chat, with typed text, images, PDF and plain text files, and with Claude Code and Codex. WhatsApp is not part of this release.
- A confirmation is a rule for the Supervisor, not a barrier: it cannot stop a Supervisor from using GitHub directly.
- When their window has another size than the Supervisor's pane, the terminal client and the Android app can show typed text in the wrong row. ([#3390](https://github.com/albiexai/synth-city/issues/3390))
- On a factory with separate users, Claude Code cannot start as a Supervisor while other Claude Code agents run there. Codex can.
- In the web terminal of a Supervisor, fast typing appears late, and the terminal does not use the full width of a wide window. ([#3562](https://github.com/albiexai/synth-city/issues/3562), [#3563](https://github.com/albiexai/synth-city/issues/3563))
- In the Android app, the last lines of the terminal are hidden when you turn the phone to landscape. ([#3560](https://github.com/albiexai/synth-city/issues/3560))
- The documentation's own development server still uses an old Vite. Do not start `vitepress dev` with `--host`. ([#3388](https://github.com/albiexai/synth-city/issues/3388))
- Native Windows and macOS are not supported for teams. Use Linux or WSL.

## [4.6.1] - 2026-12-22

Albiex Synth City 4.6.1 fixes what the first factory-launched Supervisor trial found in 4.6.0. With sign-in on, Codex team members can use Agent Mail again. A Supervisor's live output reaches the web terminal and the terminal client without manual permission changes, and survives a controller restart on a dedicated factory. The launch dialog shows the team's real models and what the default resolves to, and a stopped Supervisor can be launched again with other settings. The terminal client never ends a Supervisor terminal silently, says how to leave one, and asks before `q` quits.

- **Codex team members work with sign-in on.** Codex clears the environment of its Mail server, so the factory now passes the team context to it explicitly. Team launches only; sign-in-off behaviour is unchanged. [#2576](https://github.com/albiexai/synth-city/issues/2576)
- **Live output reaches the Supervisor terminal.** On a dedicated factory, the stream folder now sits where the agent account can reach it. The controller never changes the permissions of a folder it did not create, and it cleans up only its own session folders. When the folder is refused, the terminal still connects and shows the reason. [#2568](https://github.com/albiexai/synth-city/issues/2568), [#2587](https://github.com/albiexai/synth-city/issues/2587)
- **Supervisors survive a controller restart.** A dedicated factory can run the Supervisor tmux server as its own service, so upgrading or restarting the controller no longer ends managed Supervisors. [#2592](https://github.com/albiexai/synth-city/issues/2592)
- **Clearer Supervisor launches.** A failed launch logs and names the failed step. A Claude Code launch that waits for the shared agent configuration says so. The launch dialog lists the team's models, marks the ones the launch can't use, and shows what "Team default" resolves to. A stopped Supervisor can be launched again with other settings. [#2564](https://github.com/albiexai/synth-city/issues/2564), [#2563](https://github.com/albiexai/synth-city/issues/2563), [#2565](https://github.com/albiexai/synth-city/issues/2565), [#2566](https://github.com/albiexai/synth-city/issues/2566)
- **No silent terminal endings.** When a second client takes over typing, the first one stays open in watch mode and says who took over. Every other ending explains itself, in the web app and in the terminal client. [#2569](https://github.com/albiexai/synth-city/issues/2569), [#2574](https://github.com/albiexai/synth-city/issues/2574)

### Upgrading from 4.6.0

- **Dedicated factories with sign-in on:** install the new Supervisor tmux service, so managed Supervisors survive controller restarts. Stop managed Supervisors first. See [Keep managed Supervisors running across controller restarts](https://github.com/albiexai/synth-city/blob/v4.6.1/docs/guide/installation.md#keep-managed-supervisors-running-across-controller-restarts). Without the service, Supervisors work as in 4.6.0, and a controller restart still ends them.
- If a dedicated factory added group traverse permissions to the controller's state folders as a 4.6.0 workaround for the Supervisor terminal, remove them: the stream folder no longer lives there.
- Update the terminal client together with the controller. The 4.6.0 terminal client still works with a 4.6.1 controller, but it shows the harness's example models instead of the team's.

### Supervisor stream folder, in detail

- **The web Supervisor terminal shows live output in Dedicated mode.** The Supervisor stream folder moved from the controller's private state folder, which the agent user could not reach, to `work_root/.supervisor-streams`. The controller creates it at startup, so an upgraded factory needs no manual step; the old `supervisor-streams` folder under the state folder is no longer used and can be removed. The controller changes permissions only on a folder it has just created, uses an existing folder only when it already has the expected owner, group and mode, and at startup removes only its own session folders, including those left by 4.6.0. If another account swaps in or pre-creates the stream folder, the controller changes and deletes nothing: the Supervisor terminal still attaches and accepts input, live output is off and the terminal shows the reason (`stream_folder_refused`) until an admin removes the folder. There is one accepted exception: an empty controller-owned `0700` folder that replaces the new folder during creation becomes the stream folder, and gets mode `2750` and the shared group. The controller log names the cause and the folder's path, and is where an admin finds it. `layout.work_root` reports a generic permissions failure when that folder has the wrong owner, group or mode, but does not report unexpected entries in it. `layout.work_root` now checks that the agent user can traverse every folder on the path, and the terminal says "Live output is unavailable" when the pane's output pipe stops ([#2568](https://github.com/albiexai/synth-city/issues/2568)).

### Known limits

- A Restart that coincides with a change to the team's slot settings can stop the Supervisor and then refuse the relaunch. The page shows the reason; launch again from the Supervisor page. [#2565](https://github.com/albiexai/synth-city/issues/2565)
- If another account tampers with the Supervisor stream folder, live output turns off and the terminal says why, until an admin removes the folder. The controller log names the folder. [#2568](https://github.com/albiexai/synth-city/issues/2568)

### Terminal client (`synth`)

- Error text is red in 16-colour terminals, in both themes. [#2548](https://github.com/albiexai/synth-city/issues/2548)
- Supervisor consoles and agent panes say "Ctrl-] returns", and the action keys stay whole at 80 columns. [#2567](https://github.com/albiexai/synth-city/issues/2567), [#2597](https://github.com/albiexai/synth-city/issues/2597)
- The Supervisor launch form shows the team's default model and effort, and the team's models. [#2575](https://github.com/albiexai/synth-city/issues/2575), [#2603](https://github.com/albiexai/synth-city/issues/2603)
- `q` now asks "Quit synth?" before it quits, on the workboard and the Factories screen: `y` or `Enter` quits, and `n`, `Esc` or any other key stays. `Ctrl-C` still quits at once. In the `/` finder and the add-factory form, `q` works as before. [#2605](https://github.com/albiexai/synth-city/issues/2605), [#2608](https://github.com/albiexai/synth-city/issues/2608)
- Link headings are magenta in 16-colour terminals, so they no longer look like errors in the light theme. [#2594](https://github.com/albiexai/synth-city/issues/2594)

### Tests

- The E2E Work navigation and the Mail stall-budget tests no longer depend on timing. [#2557](https://github.com/albiexai/synth-city/issues/2557), [#2545](https://github.com/albiexai/synth-city/issues/2545)

### Documentation

- Troubleshooting says that the busy check on the shared agent configuration applies only to Claude Code: a Codex Supervisor still has its workspace trust prepared, but is never refused as busy. [#2582](https://github.com/albiexai/synth-city/issues/2582)

## [4.6.0] - 2026-12-17

Albiex Synth City 4.6.0 gives each Director a Supervisor of their own. A managed Supervisor runs in the factory like a team member. With sign-in on, its owner watches it and types into it from the web app or the terminal client, and it acts only on the teams it is bound to and its owner directs. The terminal client and the Android app now sign in and work on a factory where several people have accounts. With sign-in off, a factory keeps working as in 4.5.

- **Supervisors owned by their Directors.** With sign-in on, a Director launches their own managed Supervisor from the new Supervisor page or the terminal client, and watches, types into, stops and restarts it. The owner and the audited emergency key may type, one writer at a time; admins and the Directors of every team it serves may watch. An admin-owned factory Supervisor covers the unbound teams that admin directs.
- **The terminal client works with sign-in on.** It signs in with GitHub, remembers several factories, and adds Teams, Campaigns and Overview screens, the owned Supervisor, and panes for a work item's details, GitHub issue, pull request diff and agent output.
- **The Android app signs in and holds several factories.** It adds a factory by scanning the QR code on the Installation page, keeps a read-only session for each one, and ships as a signed APK with each release.
- **Clearer waits and recoveries.** Work says who an item waits for and why, and names the recovery that a blocked item allows. An inconclusive first-plan path check stays blocked and is retried on the next poll, so it no longer blocks automatic merge for good.

### Compatibility

- The 4.5.0 terminal client cannot read a controller that has a work item in the `deferred` category. It shows `incompatible Factory response: invalid work projection`. Update the terminal client together with the controller. The 4.6 client shows `deferred` and other new categories. [#2511](https://github.com/albiexai/synth-city/issues/2511)
- Full phone access needs a 4.6 controller, reached over HTTPS, with sign-in on. Turn on the GitHub device flow for new phone sessions: with it off, the app saves the address but cannot start sign-in, and an existing valid session still works. The app refuses a factory with sign-in off; only a debug build on the loopback address reads anonymously. Secure session storage needs an unlocked device with Android 9 or later. [#2130](https://github.com/albiexai/synth-city/issues/2130), [#2131](https://github.com/albiexai/synth-city/issues/2131), [#2133](https://github.com/albiexai/synth-city/issues/2133)
- This is the first signed Android release. A preview build installed earlier was signed with a different key, so Android cannot update it: uninstall it once, then install the 4.6.0 APK. Later releases update normally.
- With sign-in on, the older terminal routes (`cc-bridge` and `agent-bridge`) refuse a managed Supervisor's pane, also for the emergency key: HTTP `403 supervisor_pane_fenced`, or a WebSocket close 4403 with that reason. Use the Supervisor terminal instead, also for break-glass access. [#2377](https://github.com/albiexai/synth-city/issues/2377)
- Restoring a backup that this installation did not create needs review. Restore its files with dependency installation off. When the restore includes hook or MCP commands, it answers `success: false` with `confirmation_required`; review the commands, then repeat the same request with `confirmation_token` set to its `token`. Install dependencies with the separate install request, which asks for its own confirmation; a verified archive asks too when the selected inputs differ from it. A repeated install may refuse a skill folder that contains symbolic links. See the [backup API](https://github.com/albiexai/synth-city/blob/v4.6.0/docs/api/backup.md). [#1769](https://github.com/albiexai/synth-city/issues/1769)
- External Mail thread reads and replies, and request status and wait, give the same `404` for a missing item and for one the caller may not read. Other external Mail refusals keep their status codes. [#2215](https://github.com/albiexai/synth-city/issues/2215), [#2464](https://github.com/albiexai/synth-city/issues/2464)
- With sign-in on, the terminal client uses the signed-in session and ignores `SYNTH_CITY_OPERATOR_TOKEN`. Sign in with `synth sign in`, or press `I` on the workboard. [#2409](https://github.com/albiexai/synth-city/issues/2409)
- **Upgrading from 4.5:** an existing Supervisor actor gets an owner only when that is unambiguous: the only active user, or the same single Director on every team it is bound to. Other external actors stay unowned and keep their 4.5 Mail; admins can assign an eligible owner in the admin view of the Supervisor page. Dedicated installations also update the installed `agent-tmux` and `agent-config` helpers from `scripts/product-factory/`, which managed Supervisors and group-access restoration need. See [Upgrading to v4.6](https://github.com/albiexai/synth-city/blob/v4.6.0/docs/guide/upgrades-and-backups.md#upgrading-to-v46). [#2320](https://github.com/albiexai/synth-city/issues/2320)

### Supervisors

- A Supervisor actor can belong to a user. An owned actor acts only on the teams it is bound to and its owner directs, and it loses its binding when its owner loses the role. An admin-owned factory Supervisor covers the unbound teams that admin directs, and operations health says when a team is not covered. Directors have a bounded set of recovery actions. [#1953](https://github.com/albiexai/synth-city/issues/1953), [#1965](https://github.com/albiexai/synth-city/issues/1965), [#2320](https://github.com/albiexai/synth-city/issues/2320), [#2322](https://github.com/albiexai/synth-city/issues/2322), [#2323](https://github.com/albiexai/synth-city/issues/2323), [#2324](https://github.com/albiexai/synth-city/issues/2324), [#2408](https://github.com/albiexai/synth-city/issues/2408)
- The factory prepares a checkout for each Supervisor and launches it as a managed session in its own tmux server, through the same launch path as team members. It reconciles those sessions after a restart. Stop completes when it ends the server's last session. [#2325](https://github.com/albiexai/synth-city/issues/2325), [#2326](https://github.com/albiexai/synth-city/issues/2326), [#2387](https://github.com/albiexai/synth-city/issues/2387), [#2509](https://github.com/albiexai/synth-city/issues/2509)
- A managed Supervisor is identified by its pane, so it has no token to store or leak. Its Mail, writes, attachments and paste are scoped to its owner's teams, and it reads two redacted projections of the factory. Mail from a managed Supervisor shows which pane sent it. [#2327](https://github.com/albiexai/synth-city/issues/2327), [#2328](https://github.com/albiexai/synth-city/issues/2328), [#2329](https://github.com/albiexai/synth-city/issues/2329), [#2378](https://github.com/albiexai/synth-city/issues/2378), [#2442](https://github.com/albiexai/synth-city/issues/2442)
- The Supervisor terminal is confined to its bound pane. The owner and the audited emergency key may type; admins and the Directors of every team it serves may watch. One person types at a time, and each change of writer is audited. Access ends at once when the authority behind it ends, and the connection closes. [#2321](https://github.com/albiexai/synth-city/issues/2321), [#2373](https://github.com/albiexai/synth-city/issues/2373), [#2374](https://github.com/albiexai/synth-city/issues/2374), [#2375](https://github.com/albiexai/synth-city/issues/2375), [#2376](https://github.com/albiexai/synth-city/issues/2376), [#2377](https://github.com/albiexai/synth-city/issues/2377)
- The web app has a Supervisor page to launch, stop, restart, watch and type into a Supervisor, paste a screenshot, and see who owns it. [#2380](https://github.com/albiexai/synth-city/issues/2380), [#2381](https://github.com/albiexai/synth-city/issues/2381), [#2382](https://github.com/albiexai/synth-city/issues/2382)

### Terminal client (`synth`)

- Sign in with the GitHub device flow, keep a session for each factory, sign out, and switch between remembered factories. The header shows who is signed in, and refusals say what to do. [#2383](https://github.com/albiexai/synth-city/issues/2383), [#2397](https://github.com/albiexai/synth-city/issues/2397), [#2398](https://github.com/albiexai/synth-city/issues/2398), [#2409](https://github.com/albiexai/synth-city/issues/2409), [#2445](https://github.com/albiexai/synth-city/issues/2445), [#2452](https://github.com/albiexai/synth-city/issues/2452)
- New read-only screens: Teams, with members, campaign and Supervisor health and an attention preview; Campaigns, with the campaign list and its retrospective; and Overview (`H`), with the controller's counts and each active campaign's progress. The board opens on the selected team's current campaign. [#2318](https://github.com/albiexai/synth-city/issues/2318), [#2347](https://github.com/albiexai/synth-city/issues/2347), [#2348](https://github.com/albiexai/synth-city/issues/2348), [#2354](https://github.com/albiexai/synth-city/issues/2354), [#2362](https://github.com/albiexai/synth-city/issues/2362), [#2363](https://github.com/albiexai/synth-city/issues/2363), [#2404](https://github.com/albiexai/synth-city/issues/2404), [#2444](https://github.com/albiexai/synth-city/issues/2444), [#2451](https://github.com/albiexai/synth-city/issues/2451), [#2460](https://github.com/albiexai/synth-city/issues/2460)
- The Supervisor screen watches and types into the owned Supervisor, and launches, stops, restarts and reconnects it. [#2385](https://github.com/albiexai/synth-city/issues/2385), [#2386](https://github.com/albiexai/synth-city/issues/2386)
- **Panes** follow the selected item: Details (`d` or `Enter`), the GitHub issue (`i`), the pull request's files and diff (`D`), and the newest output of the item's agent (`L`). `Tab`, `Shift+Tab` and `Shift+↑`/`↓` move focus and the item, `f` fills the screen with a pane, and `Esc` closes it. A pane waits 250 ms for the selection to stop, and GitHub answers are kept for 5 minutes. The Agent pane only reads, and `r` looks for the agent again. Below 100 columns one pane shows at a time. `?` help and the list's footer show the pane keys, and the help scrolls. See the [client README](https://github.com/albiexai/synth-city/blob/v4.6.0/clients/synth/README.md#panes). [#2517](https://github.com/albiexai/synth-city/issues/2517), [#2518](https://github.com/albiexai/synth-city/issues/2518), [#2519](https://github.com/albiexai/synth-city/issues/2519), [#2538](https://github.com/albiexai/synth-city/issues/2538), [#2539](https://github.com/albiexai/synth-city/issues/2539), [#2549](https://github.com/albiexai/synth-city/issues/2549), [#2552](https://github.com/albiexai/synth-city/issues/2552)
- Keys stand out from their descriptions, labels from values, and each state has its own colour on every screen. Error text stays red in 256-colour terminals such as tmux. The client moved to Bubble Tea v2, Lip Gloss v2 and Glamour v2. [#2515](https://github.com/albiexai/synth-city/issues/2515), [#2516](https://github.com/albiexai/synth-city/issues/2516), [#2532](https://github.com/albiexai/synth-city/issues/2532), [#2543](https://github.com/albiexai/synth-city/issues/2543)
- A work item shows its pull request link and how old its observation is. The client shows its own and the controller's version, and says which one needs an update. [#2333](https://github.com/albiexai/synth-city/issues/2333), [#2343](https://github.com/albiexai/synth-city/issues/2343), [#2405](https://github.com/albiexai/synth-city/issues/2405), [#2402](https://github.com/albiexai/synth-city/issues/2402)
- Each release attaches `synth` for Linux and macOS, on amd64 and arm64, with a `synth-SHA256SUMS` checksum file. The release notes say how to check a download. [#2331](https://github.com/albiexai/synth-city/issues/2331), [#2424](https://github.com/albiexai/synth-city/issues/2424)

### Android app

- Sign in with the GitHub device flow and keep one read-only session for each factory, encrypted with the Android Keystore. Switch between remembered factories. Removing one tries to sign out at that factory, then forgets the local address and session even when the factory can't be reached. A session the factory did not revoke may stay valid until it expires. [#2130](https://github.com/albiexai/synth-city/issues/2130), [#2127](https://github.com/albiexai/synth-city/issues/2127), [#2131](https://github.com/albiexai/synth-city/issues/2131), [#2132](https://github.com/albiexai/synth-city/issues/2132), [#2350](https://github.com/albiexai/synth-city/issues/2350), [#2351](https://github.com/albiexai/synth-city/issues/2351), [#2357](https://github.com/albiexai/synth-city/issues/2357)
- **Connect a phone.** On the Settings in force tab of the Installation page, an admin sees a QR code and the same text. The app scans it, or takes a typed address, and asks you to confirm the factory before adding it. The page shows the code only when sign-in is on, the GitHub device flow is on and the public URL is HTTPS. The code holds the public URL and the factory id, and no secret. [#2128](https://github.com/albiexai/synth-city/issues/2128), [#2129](https://github.com/albiexai/synth-city/issues/2129), [#2133](https://github.com/albiexai/synth-city/issues/2133)
- The Overview shows the current campaign's work by default, deferred work, and the controller's version with update guidance. Unavailable campaign data is told apart from missing records, and a refusal from missing access. [#2272](https://github.com/albiexai/synth-city/issues/2272), [#2366](https://github.com/albiexai/synth-city/issues/2366), [#2388](https://github.com/albiexai/synth-city/issues/2388), [#2389](https://github.com/albiexai/synth-city/issues/2389), [#2411](https://github.com/albiexai/synth-city/issues/2411), [#2513](https://github.com/albiexai/synth-city/issues/2513), [#2402](https://github.com/albiexai/synth-city/issues/2402)
- Each release attaches a signed APK, with its SHA-256 and the signing certificate's fingerprint to compare. [#2332](https://github.com/albiexai/synth-city/issues/2332), [#2422](https://github.com/albiexai/synth-city/issues/2422), [#2430](https://github.com/albiexai/synth-city/issues/2430)

### Work and delivery

- Work names who a verifying item waits for, explains verification and automatic merge waits, and names the recovery action that a blocked revision review allows. A first-plan path hold says why it holds and who acts. When an accepted, unheld, green PR stays held beyond one poll interval, the Leader gets one notice with the reason and the recovery. [#2140](https://github.com/albiexai/synth-city/issues/2140), [#2153](https://github.com/albiexai/synth-city/issues/2153), [#2203](https://github.com/albiexai/synth-city/issues/2203), [#2418](https://github.com/albiexai/synth-city/issues/2418), [#2529](https://github.com/albiexai/synth-city/issues/2529)
- An inconclusive first-plan path check stays blocked and is checked again on the next poll, instead of blocking automatic merge for that head for good. [#2534](https://github.com/albiexai/synth-city/issues/2534)
- General and security reviews of a head are recorded separately. Work remaining refusals say why. Recovery proposals reach the Leader across escalations. [#2448](https://github.com/albiexai/synth-city/issues/2448), [#2476](https://github.com/albiexai/synth-city/issues/2476), [#2486](https://github.com/albiexai/synth-city/issues/2486)
- Campaigns can exclude issues by label and correct their selectors. Scoped Work shows issues that have not started. [#2141](https://github.com/albiexai/synth-city/issues/2141), [#2396](https://github.com/albiexai/synth-city/issues/2396)
- Each member card on a team page shows the member's current item and the next queued items. A saved repository shows its charter templates with the current plan limit. [#1413](https://github.com/albiexai/synth-city/issues/1413), [#1420](https://github.com/albiexai/synth-city/issues/1420)

### Installation and operations

- Settings in force can copy the `.env` line for a setting; a secret's value is never copied. [#2526](https://github.com/albiexai/synth-city/issues/2526)
- Installation health checks the agent terminal on sudo-rs, and reports dispatch worktree entries the shared group cannot write. Operations health reports disabled workspaces with provisioning errors and explains unavailable workspace pools. Team Directors can read their scope's workspace readiness. [#2256](https://github.com/albiexai/synth-city/issues/2256), [#2339](https://github.com/albiexai/synth-city/issues/2339), [#2432](https://github.com/albiexai/synth-city/issues/2432), [#2433](https://github.com/albiexai/synth-city/issues/2433), [#2434](https://github.com/albiexai/synth-city/issues/2434)
- The Users page shows removed users, with who removed them when that was recorded, and the date of the current bootstrap claim. [#2230](https://github.com/albiexai/synth-city/issues/2230)

### Fixes

- A Dedicated workspace reset restores group access as the agent first. Literal tmux text keeps a trailing semicolon. Hooks without saved IDs show as read-only. [#1781](https://github.com/albiexai/synth-city/issues/1781), [#2337](https://github.com/albiexai/synth-city/issues/2337), [#2394](https://github.com/albiexai/synth-city/issues/2394)
- A queued inbox check accepts a signed-in team Director. A pull summary answers `503` when check observations are unavailable. Expired work item fields load before verification is observed. [#2262](https://github.com/albiexai/synth-city/issues/2262), [#2440](https://github.com/albiexai/synth-city/issues/2440), [#2491](https://github.com/albiexai/synth-city/issues/2491)
- The shared native cost-reader cache is bounded by retained bytes, after a measurement of the controller's memory growth. [#2488](https://github.com/albiexai/synth-city/issues/2488), [#2495](https://github.com/albiexai/synth-city/issues/2495)

## [4.5.0] - 2026-12-13

Albiex Synth City 4.5.0 lets more than one person use a factory. People sign in with GitHub, each has a role, and each team has its own Directors. It also adds installation health, so a factory can check its own setup and show how to fix what is wrong.

- **Sign-in is optional.** With sign-in off (the default), a factory works like 4.4.4 with the Director key, with one exception described under Compatibility.
- **Users, roles and team Directors.** Admins admit GitHub accounts as admins or members and assign each team's Directors. With sign-in on, team actions need a Director of the target team. The operator key becomes an audited emergency key that can act on every team.
- **Installation health** in the web app and as `synth-city doctor`, with findings and fixes. Guided scope activation shows readiness observations; in 4.5 they are advisory and do not block starting a team.
- **A grouped sidebar** with recent pages and a page switcher (Command+K on macOS, Ctrl+K elsewhere).
- **Fixes from a full release review** (UR-F1 to UR-F10).

### Compatibility

- With sign-in off, actions that go through the new authority check on behalf of a person (Admin, Team Director and User actions, and Settings writes when a key is configured) refuse a request that also carries a current Agent Mail session, with `403 director_action_not_via_mail`, even when the operator key is valid. Routes that admit an eligible Mail session keep that path; for example, a current MCP session can still paste into its own live pane. Routes with a direct key check are unchanged. Agents that use the Agent Mail MCP server never send the key, so they are not affected.

### Multi-user

- Admins can admit GitHub accounts, manage admins and members, and assign team Directors. The team page identifies the creator and Directors. Guards protect the bootstrap admin, the last admin and the last Director of each team. [#2081](https://github.com/albiexai/synth-city/issues/2081), [#2090](https://github.com/albiexai/synth-city/issues/2090), [#2093](https://github.com/albiexai/synth-city/issues/2093)
- GitHub browser and device sign-in use revocable sessions and pin the account by GitHub user ID. The emergency operator key can claim or unlink the bootstrap admin. [#2083](https://github.com/albiexai/synth-city/issues/2083), [#2084](https://github.com/albiexai/synth-city/issues/2084), [#2085](https://github.com/albiexai/synth-city/issues/2085), [#2088](https://github.com/albiexai/synth-city/issues/2088)
- Reads and actions use the current user, role and team assignment. The web app waits for sign-in before protected reads and updates its session and permissions after relevant refusals. Terminal viewing uses discovered sessions and scoped tickets. [#2086](https://github.com/albiexai/synth-city/issues/2086), [#2087](https://github.com/albiexai/synth-city/issues/2087), [#2191](https://github.com/albiexai/synth-city/issues/2191), [#2214](https://github.com/albiexai/synth-city/issues/2214), [#2219](https://github.com/albiexai/synth-city/issues/2219), [#2221](https://github.com/albiexai/synth-city/issues/2221), [#2258](https://github.com/albiexai/synth-city/issues/2258)
- The docs cover [users and Directors](https://github.com/albiexai/synth-city/blob/v4.5.0/docs/guide/users-and-team-directors.md), [API authority](https://github.com/albiexai/synth-city/blob/v4.5.0/docs/api/v4.5-authority.md), and [refusal codes](https://github.com/albiexai/synth-city/blob/v4.5.0/docs/reference/v4.5-refusals.md). [#2208](https://github.com/albiexai/synth-city/issues/2208), [#2210](https://github.com/albiexai/synth-city/issues/2210)

### Installation health

- Use `synth-city doctor` or the [Installation page guide](https://github.com/albiexai/synth-city/blob/v4.5.0/docs/guide/installation-health.md) to check the machine, repository, harnesses, team, and sign-in setup. Settings in force shows effective settings and flags those that require a restart. [#2068](https://github.com/albiexai/synth-city/issues/2068), [#2069](https://github.com/albiexai/synth-city/issues/2069), [#2070](https://github.com/albiexai/synth-city/issues/2070), [#2072](https://github.com/albiexai/synth-city/issues/2072), [#2074](https://github.com/albiexai/synth-city/issues/2074), [#2075](https://github.com/albiexai/synth-city/issues/2075), [#2209](https://github.com/albiexai/synth-city/issues/2209)
- Health and activation readiness surface required findings and warnings. Directors can acknowledge eligible warnings with a reason. Admins can preview and run registered fixes, including refreshing checks and rechecking scope readiness. [#2071](https://github.com/albiexai/synth-city/issues/2071), [#2073](https://github.com/albiexai/synth-city/issues/2073), [#2227](https://github.com/albiexai/synth-city/issues/2227), [#2228](https://github.com/albiexai/synth-city/issues/2228), [#2229](https://github.com/albiexai/synth-city/issues/2229), [#2242](https://github.com/albiexai/synth-city/issues/2242)

### Navigation

- The sidebar groups Teams, Insights, Harnesses and Agent Mail, keeps recent pages, and offers a collapsed menu. Press Command+K on macOS or Ctrl+K elsewhere to switch pages. [#2169](https://github.com/albiexai/synth-city/issues/2169), [#2170](https://github.com/albiexai/synth-city/issues/2170), [#2171](https://github.com/albiexai/synth-city/issues/2171)
- The sign-in and readiness interfaces fit narrow screens, and the Directors panel keeps assignment actions in a predictable order. [#2206](https://github.com/albiexai/synth-city/issues/2206), [#2249](https://github.com/albiexai/synth-city/issues/2249), [#2255](https://github.com/albiexai/synth-city/issues/2255)

### Agent Mail

- Browser Mail acts within the signed-in user's authority. A bound Supervisor's external actor sees its current teams and can send within that binding. Refusals for out-of-scope sends omit recipient details. [#2194](https://github.com/albiexai/synth-city/issues/2194), [#2201](https://github.com/albiexai/synth-city/issues/2201), [#2212](https://github.com/albiexai/synth-city/issues/2212)
- Native wake observations refresh from live, bound sessions. Installation checks report harness-specific Mail setup, and the CLI can install the Mail integration for supported harnesses. [#2070](https://github.com/albiexai/synth-city/issues/2070), [#2108](https://github.com/albiexai/synth-city/issues/2108), [#2154](https://github.com/albiexai/synth-city/issues/2154)

### Fixes

- GitHub secondary rate limits without a Retry-After header still enter the rate-limit path. Rejected browser verification codes report a sign-in code the UI can act on. [#2253](https://github.com/albiexai/synth-city/issues/2253), [#2185](https://github.com/albiexai/synth-city/issues/2185)
- The Users page can open the account that already owns a login, and the Directors panel labels a Director's self-removal action. [#2235](https://github.com/albiexai/synth-city/issues/2235), [#2238](https://github.com/albiexai/synth-city/issues/2238), [#2240](https://github.com/albiexai/synth-city/issues/2240)
- Campaign retrospectives retain incomplete check evidence and correctly aggregate check time and file-change values. [#1581](https://github.com/albiexai/synth-city/issues/1581), [#2113](https://github.com/albiexai/synth-city/issues/2113), [#2114](https://github.com/albiexai/synth-city/issues/2114), [#2115](https://github.com/albiexai/synth-city/issues/2115)
- A recovery merge's work-remaining block points to the landed source head. [#2024](https://github.com/albiexai/synth-city/issues/2024)
- Repository label checks follow GitHub's pagination links for repositories with more than 100 labels, so the ready and lane labels are no longer reported as unknown. [#2303](https://github.com/albiexai/synth-city/pull/2303)

### Fixes from the release review

- UR-F1: with sign-in on, a member can preview, watch or attach only sessions bound to a team they direct, on both bridges. [#2278](https://github.com/albiexai/synth-city/issues/2278), [#2289](https://github.com/albiexai/synth-city/pull/2289)
- UR-F2: each user keeps up to eight live browser Agent Mail actors per admission. Extra actors are retired, and their records are kept. A tab reuses its actor, and credentials are looked up by hash. [#2279](https://github.com/albiexai/synth-city/issues/2279), [#2291](https://github.com/albiexai/synth-city/pull/2291)
- UR-F3: the anonymous sign-in endpoints are rate-limited, a browser sign-in state completes only once, and device polls that fail or are cancelled no longer stay claimed. [#2280](https://github.com/albiexai/synth-city/issues/2280), [#2288](https://github.com/albiexai/synth-city/pull/2288), [#2297](https://github.com/albiexai/synth-city/issues/2297), [#2300](https://github.com/albiexai/synth-city/pull/2300)
- UR-F4: with sign-in off, an agent can paste attachments into its own bound session again, an outside tool never bound to a team sees the full roster, and a removed user can be added again. [#2281](https://github.com/albiexai/synth-city/issues/2281), [#2293](https://github.com/albiexai/synth-city/pull/2293)
- UR-F5: `/clear` keeps the MCP wake session through native hook lifecycle events. [#2282](https://github.com/albiexai/synth-city/issues/2282), [#2294](https://github.com/albiexai/synth-city/pull/2294)
- UR-F6: installation health no longer degrades on fresh harness results that are only not measurable; failed required observations and stale checks still degrade it. Fixed findings resolve, acknowledgements stay stable and the checks make fewer GitHub reads. [#2283](https://github.com/albiexai/synth-city/issues/2283), [#2298](https://github.com/albiexai/synth-city/pull/2298)
- UR-F7: a slot keeps its launch mode, the Users page and Sign out stay available after a failed read, and sign-out clears navigation state. [#2284](https://github.com/albiexai/synth-city/issues/2284), [#2287](https://github.com/albiexai/synth-city/pull/2287)
- UR-F8: the Installation page asks for a Director key after a key refusal and does not go blank when the same credential's auth state refreshes. With a replacement credential, the page waits only while that credential's auth read is pending; the server then decides whether the checks can be read. [#2285](https://github.com/albiexai/synth-city/issues/2285), [#2295](https://github.com/albiexai/synth-city/pull/2295)
- UR-F9: file downloads revoke their temporary link later so Safari can finish them, the page switcher uses the standard modal size, and team labels are consistent. [#2286](https://github.com/albiexai/synth-city/issues/2286), [#2296](https://github.com/albiexai/synth-city/pull/2296)
- UR-F10: the obsolete Milestone moves card is removed from Teams → Autonomy. [#2290](https://github.com/albiexai/synth-city/issues/2290), [#2299](https://github.com/albiexai/synth-city/pull/2299)

### Documentation

- The documentation refreshed after 4.4.4 now covers both sign-in modes: every route's authority, the security model, troubleshooting with `synth-city doctor`, the glossary and the settings reference. [#2304](https://github.com/albiexai/synth-city/pull/2304)

## [4.4.4] - 2026-12-05

Albiex Synth City 4.4.4 is a short release that ran alongside planning for 4.5. It makes the campaign retrospectives' numbers right, adds a way to deliver accepted work after its budget runs out, and brings oh-my-pi (omp) in as a harness for isolated trials.

- **Retrospective numbers are corrected** for CI share, review time and deferrals, and the pace summary reads more clearly.
- **Accepted work can be delivered after its budget is spent,** through an evidence-checked route instead of a hand merge.
- **oh-my-pi (omp)** is a new harness for isolated trials, with Agent Mail and unattended-question safety. Using it with a real provider waits for a credential boundary and a separate terms decision.
- **An opt-in memory diagnostic** for the controller's idle memory growth (#1576). It is off by default; the live diagnosis follows this release.
- **The Android preview** gains a member's read-only terminal, clearer navigation and a rebuilt Overview.

### Added

- **Delivering accepted work after the continuation budget is exhausted.** A maintenance API action, `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/merge-accepted-delivery`, takes the full expected head SHA. It verifies the tracked pull request, a current independent acceptance, the required checks and the delivery policy at that exact head. It records an operator audit event and settles the work item through the normal merge and issue-closure path (#1956).

- **oh-my-pi (`omp-cli`) as a harness for isolated trials.** It appears in Teams, Live sessions, Harnesses and the Go TUI/CLI client (`clients/synth`). It launches plain or resumes an exact session, and reads team activity from its bound tmux pane. Agent Mail works through a trusted shared extension, with authenticated startup, heartbeat and shutdown, and the harness page shows launch readiness. Unattended sessions cannot stop on a question: `ask` is disabled and denied, answerable tool approvals are denied, and a verified host-only wait is escalated. The design is in `docs/superpowers/specs/2026-12-05-omp-harness-design.md`. Real-provider use is not enabled: it waits for an OAuth-only credential boundary and the Director's terms decision (#2021, #2022, #2023).

- **An opt-in controller memory diagnostic.** With `memory_diagnostics_enabled` (off by default; `memory_diagnostics_interval_seconds` defaults to 600), the controller samples its 20 fastest-growing allocation sites, its resident memory and the readable cgroup v2 memory. It keeps the samples in private rotating JSON lines, readable only through an operator-authenticated route (#1576).

- **The team summary names its active campaign.** It now includes the active campaign's ID, so clients can link a team's progress to the exact campaign (#2034).

- **Android preview:**
  - campaign headlines from the controller's counts, and Work scoped to the team's live campaign, with a This campaign / All time choice (#2030, #2033);
  - a team member's live terminal, read-only, fitted to 80 columns, with full screen in landscape (#2045);
  - the Work count says how many issues are in scope, apart from the tracked Work rows shown (#2035);
  - navigation and factory identity: no Up arrow on the root tabs, a square mark with the factory name and origin, a visible Refresh, and orange kept for real actions (#2054, #2060);
  - a rebuilt Overview: observation age first, scheduler state apart from repository intake, "Needs you" first, one card per active campaign, and counts that open exactly the items they counted (#2055, #2061).

### Fixed

- **Retrospective CI and review numbers.** The slowest required check now counts the time until the required job completes, including its shard jobs, not the gate job's own short runtime. V1's review time is counted. Deferrals count issues, not attempts (#2036).

- **CI share of item time** shows a partial value with its coverage, instead of Unknown, when at least five items are measured (#2038).

- **Pace summary readability.** The figure labels are readable, applied changes show their default values, dates use one format, and there is no zero-size chart (#2037).

### Documentation

- The v4.5 plans: the campaign design, installation health, multi-user steps 1 to 3, and screen mockups for the builders (`docs/superpowers/`; #978, #2041, #2048, #2051, #2052, #2053).

## [4.4.3] - 2026-12-05

Albiex Synth City 4.4.3 is a short cleanup release. It finishes work left open by earlier campaigns, so that 4.5 can focus on sharing a factory.

- **Campaign retrospectives** are easier to read and gain a pace summary.
- **Campaign progress** means the same thing on every screen.
- **Work** opens on the active campaign.
- **Fewer runs need a Supervisor:** routing and merge dead ends are closed.
- **Two client previews:** a terminal client (Go TUI) and a read-only Android app.

The backend test baseline is about 7,500 cases. The planned cut to 5,600 was dropped (#1577).

**Not in this release:** idle backend memory growth (#1576, reproduced live, planned for 4.5); further test-suite folds (#1694, #1710, moved to the Backlog).

### Added

- **A "Pace at a glance" card on a finished campaign's Overview.** After the freeze, the team's Supervisor (or the Leader when there is no Supervisor) writes a short, numbered distillation of the campaign's pace with a structured tool. The controller checks every quoted figure against the frozen snapshot and refuses any submission whose numbers don't match. Only checked summaries are stored. The card is marked as judgement, names its author and shows its snapshot version (#1995).

- **A terminal client (preview).** The Go TUI observes a controller's teams, work and Supervisor status from the terminal, including a team's Supervisor that runs outside tmux, and can watch an agent's pane read-only (#1919, #1954, #1966).

- **An Android app (preview).** A read-only Android prototype shows a factory's Overview dashboard, Work and item details with GitHub links, Teams and Supervisor status, and campaign progress, in the Blue-Hour theme. Until sign-in lands in 4.5 it is meant for a disposable controller only (#1973, #1977, #1978, #1982, #1983, #1987, #1988, #1989, #1990).

- **Groundwork for managed Supervisor runs.** The controller can own and observe a Supervisor run on the factory's own machine. It is not enabled in this release; launching managed Supervisors arrives with 4.6 (#1958).

- **Work opens on the active campaign.** When the team has an active campaign, the Work view shows that campaign's items by default, with an explicit "All time" choice. Counts always name their scope. The work-items read accepts a `campaign_id` filter (#2020).

### Changed

- **The controller UI and documentation adopt the Blue-Hour Control Room and Transit Enamel theme**, replacing the legacy near-black and green palette with Blue-Hour navy dark surfaces, warm fog light surfaces, and Signal Orange interactive accents (#1974).

- **Healthy, running, active and completed states now use `--success` (AI Teal)** instead of sharing `--primary` with buttons, links and active navigation, reserving Signal Orange for user actions and armed Interactive terminals (#1974).

- **Documentation typography uses self-hosted SIL OFL 1.1 fonts (`Newsreader`, `Hanken Grotesk`, `JetBrains Mono`)** bundled with their licence, removing the external Google Fonts request for private-network factories (#1974).

- **The retrospective's Details tab is split into Quality (CI, Friction, Design reviews) and Lessons (agents' views, applied changes, unacted suggestions).** Agents' replies, lessons and suggestions render as Markdown. Each agent's views appear once, with replies frozen in the final snapshot marked, and long or older replies collapse. Old `?tab=details` links open Quality (#1992).

- **One definition of campaign progress.** Issues closed without delivery, such as duplicates or not-planned issues, are left out of the campaign's scope and reported separately. The web Overview and the campaigns read now agree on "done of in scope" (#2019).

- **`bump-version.sh` syncs `docs/changelog.md`, and the release-version test reads the version from the newest `CHANGELOG.md` section** instead of a pinned value. The release step is: add the version's changelog section, then run `bump-version.sh` (#1957).

- **Mobile-only and TUI-only pull requests skip the product test suites.** The Go TUI client has its own CI workflow (#1971).

### Fixed

- **Dispatch routes an area's item to any free builder with that area,** not only the first one listed, so a second builder in an area is no longer idle while items queue (#1864).

- **Auto-merge proceeds when only optional checks are unstable** and every required check is green (#1955).

- **Amendment, recovery and handoff dead ends are closed:** a revision active when the first PR opens can be submitted; a base conflict after a settled accepted revision has a route at the amendment cap; and a new owner after a handoff can amend (#1379).

- **An in-progress dispatch report that names a lease must name the item's current one.** A stale or foreign lease is refused and recorded, instead of silently accepted. A report without a lease still counts as activity (#1910).

- **The retrospective's CI section reads end sizes and recent timings,** not only start sizes (#1952).

- **The Work view shows deferred, split and waiting items like the other categories, and remembers its filters per tab,** including when the sidebar reopens the current page (#1937, #1938, #2014).

- **The Overview keeps its seven status tiles in one row on desktop** (#2015).

- **Dates and joined lists use one consistent format**, including backup dates. The Work and Repository pages show an item's title once, harness headings are no longer doubled, and the Codex CLI harness has its correct name (#1167).

## [4.4.2] - 2026-12-03

Albiex Synth City 4.4.2 covers four themes: a substantially richer campaign retrospective, a summary-first Overview, reduced server load, and test-suite reform. The retrospective gains three tabs with a dedicated CI detail page, CI suite-size tracking with per-repository growth and daily trend, review rounds with blocking-cause data by size band, queue-split analysis at the dispatch limit, unaccounted time by reason, change-marker before-and-after evidence, a design-review gate, and finish lesson requests from each role. The Director can now start a second campaign and adjust an active campaign's start date. The Overview is redesigned to answer the morning questions in about two screens; split items and holds no longer raise false attention alerts. Polling cadence drops, identical heavy reads are shared and budget-capped, write-lock contention is reduced, and the most expensive queries are eliminated. The backend test suite falls from 11,220 to 7,506 collected cases, and end-to-end flows for every major UI feature are enforced by a feature map in CI.

**Not in this release (planned for 4.5):** the rest of the test-suite cut, to at most 5,600 backend cases (#1577); idle backend memory growth (#1576); stale continuation context (#1379); date-format corrections (#1167); a push-based change feed instead of polling (#1903); the dispatch-status lease check (#1910); audited required-check change markers (#1885); Work and Overview category and filter corrections (#1937, #1938).

### Added

- **The campaign retrospective page has three tabs—Overview, Analysis, Details—with a dedicated CI detail page.** Sections are visually distinct and URL-driven; the CI detail page has its own route and deep links from the retrospective (#1571 parts 1–7b).

- **CI suite size, timing and trend appear in the retrospective.** Suites are configurable per repository scope with bounded JUnit evidence. The retrospective shows total size, a daily trend, growth versus review rounds, a per-repository breakdown, and a headline tile and trend chart (#1580 parts 1–4b-ii).

- **Review rounds and blocking-cause data are recorded and shown by size band.** The cause of each blocking finding is captured at review; the retrospective shows rounds per item, first-pass acceptance rate, and a cause breakdown (#1573 parts 1–2).

- **Queue time is split at the dispatch limit.** Using a proven-occupancy rule, the time queued items waited is split into time at the dispatch limit, time with a builder free, paused time and unknown time. The measure and its split appear on the Analysis tab, and Bottlenecks names "Waiting for dispatch (a builder was free)" with the time at the limit as context (#1569 parts 1–4, #1906, #1923).

- **Unaccounted time is broken down by reason** on the campaign page (#1564, #1845).

- **"Where the time went" labels its totals as summed across items** and shows per-item averages (#1563).

- **Change markers show stage waits and CI share before and after**, and a Copy evidence control copies a marker's full evidence, including stages hidden by the threshold (#1570, #1883, #1916).

- **A design review against the mockup is required before the campaign can finish.** Settings, reference admission, verifier verdicts and evidence, and the finish gate are wired up; screenshots are not stored (#1578 parts 1–3).

- **Finish lesson requests are visible until and after the freeze.** The Supervisor's request shows as pending before Freeze now. The Leader is asked only about what it saw (plans, reassignments, splits, escalations). The Director's ask stays after the finish; Agents' views lists every ask, not only the latest (#1572, #1574, #1575).

- **The Director can start a second campaign and adjust an active campaign's start date.** The team's first-dispatch time is offered as the default (#1589, #1637 parts A–B).

- **The Overview is redesigned as a summary-first page.** A factory status line now reports scheduler-stopped, recovery-only, and intake-blocked states in amber with a details link. Each team appears as a compact row: name, run state, campaign progress bar, attention badge, next actor. The full campaign card, full team summary cards, Active work, and the Repositories section are removed; filters collapse to a Filter button with removable chips (#1647 parts 1–6, 3a–3b).

- **A Documentation link in the sidebar and in-app links point to the documentation site** (#1818).

- **Slot changes (model and member rotations) are recorded** so retrospectives can count them (#1455).

### Changed

- **The backend test suite fell from 11,220 to 7,506 collected cases (−33%).** Five batches covered core dispatch and GitHub, harnesses and sessions, retrospectives and Agent Mail, and frontend unit tests (#1584–#1588). The ≤5,600 target was not fully met; the remaining cuts move to 4.5 (#1577). End-to-end flows for every major UI feature are now enforced by a feature map in CI (#1579 parts 1–8b).

- **Split items and deliberate holds no longer appear as attention items.** They are shown as "Split into N parts" or "Waiting for #N" (#1904, #1905).

- **Factory pages poll every 15–30 seconds, pause when hidden, and refresh after an action.** One live-campaign list is shared across the page (#1648, #1760).

- **Identical heavy reads are shared across clients** with a short cache and ETag/304 support. Per-client read budgets return 429 with Retry-After when a client overruns its limit (#1901, #1902).

- **Team summary observations use a single shared flight with a 10-second cache**, with a health finding when overloaded (#1515, #1651).

- **ESLint errors are resolved and `npm run lint` runs as a required CI check** (#1661, #1744, #1746).

### Performance

- **SQLite write-lock contention is reduced.** The write lock is no longer held across GitHub calls or workspace provisioning, and the owner-observation pause closes its write transaction on every exit. Hot lookups for request authentication, Mail audience, campaign ask, check-run scope and context keys are indexed (#1717, #1718, #1719).

- **The most expensive backend queries are eliminated.** N+1 queries in the attempt collector and snapshot builder, full-snapshot JSON round-trips, empty-set JOINs, watcher deferral queries, per-poll historical scans, and redundant dispatch and approval reads are removed. The snapshot build reads PR facts and starts instrumentation once per build (#1656, #1658, #1659, #1660, #1678, #1679, #1680, #1685, #1928, #1946).

- **The first campaign page load after a restart is no longer held up by a cold cost-reader cache** (#1568).

### Fixed

- **Settling a merged revision no longer fails and rolls back the whole GitHub poll** (#1770).

- **A scope amendment is no longer refused as `amendment_baseline_unverifiable`** when the approved plan stored its paths as intended paths (#1793).

- **A scoped summary read no longer fails with `source_changed` or `fence_changed` whenever another item writes** (#1875).

- **A failed non-required check run no longer blocks promotion** when required checks are configured (#1847).

- **Item size excludes generated, vendored and lock files** (#1874).

- **CI timing also counts commit statuses, not only check runs**; source labels tell them apart (#1582, #1764, #1765).

- **A gate check's workflow run is keyed on its run id**, so CI timing no longer merges two runs of the same workflow on the same head (#1567).

- **One cost reader serves every member**, and file descriptors are closed on cache hits (#1655).

- **Auto-merge final authority checks are deduplicated**, fixing initial-fence drift and CI-signal guard behaviour (#1657).

- **MCP server headers and environment variables are masked in API responses.** Storing a masked placeholder leaves the credential unchanged; connection tests use the raw stored value. Project and global entries are kept distinct when names collide (#1740, #1820).

- **The Teams page no longer shows an empty roster while loading or after a failed read** (#1833).

- **Unattributed campaign cost evidence is now shown in the UI** (#1509).

- **The campaign page's reason codes, stage labels, item-time bands and cost details share one set of formatters, and the UI has one API client**, removing drift between pages (#1662, #1663, #1756, #1757).

- **The "recording began" label shows the date**, not the Synth City version (#1583).

## [4.4.1] - 2026-11-30

Albiex Synth City 4.4.1 fixes the campaign retrospective. In 4.4.0 a campaign page could hold gigabytes of memory, and on the v4.4 campaign it showed numbers that were wrong: item time in hundreds of days, no merged pull requests, unknown cost for every member and the dispatch queue as the top bottleneck. Upgrading recalculates every snapshot (calculation version `campaign-snapshot-v14`). A campaign frozen on 4.4.0 keeps its stored numbers; recompute it to apply the fixes.

### Fixed

- **A campaign page no longer exhausts the server's memory.** Every snapshot build read every agent session log whole and parsed it again, about 1 GB per build and 2.8 GB for four page loads at once. Each log is now read once per version of the file, line by line, and kept as compact facts. Concurrent page loads share one build, and the snapshot cache is keyed on the team's own records, so unrelated factory activity no longer empties it (#1565).
- **An automatic merge ends its attempt.** Synth City records its own merges without a merge time; the attempt then ran on to the snapshot time, so item time and "unaccounted" time grew without end, and the reviewer's time with it. Such a merge now ends the attempt, is dated from the pull request facts or the item's merge time, and is joined to its pull request, so Size counts the merged pull requests and their lines and files, and item time is split by size.
- **Item time starts at the first dispatch,** not when the issue was admitted; time waiting in the queue before then is not item time. Only a wait between a failed attempt and its next dispatch is "Waiting for dispatch".
- **Required checks count the jobs they wait for.** A required gate check is measured from the first job of its workflow run on that head, so test shards are part of its time. Skipped check runs are not CI measures.
- **Cost is read for Codex members again, and the current models are priced.** The current Claude and GPT models are priced from the published API price lists (as of 2026-11-29), including OpenAI's long-context tier and provider-prefixed model ids; Claude Sonnet 5 is priced at its current $2 / $10. Agent logs writable only by the agent's own private group are read. The cost tile says that only each member's current session is covered.
- **Waits on a decision count decisions:** a wait for a Mail reply or an answer on screen is "waiting on someone" in where the time went, not a decision. The tile adds the median and the longest wait.
- **A measured zero is shown, marked partial,** when the only gap is that recording began during the campaign; any other gap stays unknown. The last four hours say when nothing is above the thresholds.
- **Before and after each change** shows each change's before and after values, treats saves less than a second apart as one change, and says "No item dispatched and merged since" when nothing followed. Pausing and resuming the team are shown as paused periods, not as changes.
- **Readable names:** reviewers and other members are shown by their slot's name instead of "Member #57", required checks by their check name, and an unexpanded workflow expression never appears in a check name.
- **Clearer page:** throughput is counted per day for a campaign shorter than three weeks; non-required checks are grouped by workflow; each unknown reason is listed once; the recording notice says in one sentence when recording began; "Where the time went" says how often review asked for changes; the questions sent to agents include item time, the time split and hand merges.

## [4.4.0] - 2026-11-29

Albiex Synth City 4.4.0 delivers four themes: multi-team dispatch, campaign retrospectives, settings hardening, and operator tooling for the Supervisor. Teams now route work by GitHub milestone and capability tier, and dispatch worktrees are provisioned automatically as scope capacity grows. The Director can pause new dispatch for a team, and the Leader can reroute an initial plan to another builder and withdraw a queued handoff. The Audit page is renamed Insights and gains a Retrospectives tab that shows a campaign from first dispatch through cost, bottleneck diagnosis and asks, with a live campaign page from which the Director asks agents for their views and finishes and freezes the campaign. Repository settings, including the review hold label, effort ceiling, required checks, the other delivery-policy fields, amendment safety bounds, continuation reasons and verifier roles, are editable in the UI with change history. The Director can list external Agent Mail actors and revoke, rotate or restore their credentials. The Supervisor gains a check-in script, a split helper and a merge audit.

**Not in this release (planned for 4.5):** the installation programme (#979); the Antigravity harness, whose Agent Mail gate stays closed (#740); the TypeScript 7 and mcp 2.3 upgrades (#1159, #1161); the live `tools/list_changed` notification (#1321); a structured needs-split escalation (#1287); tier escalation after repeated failed reviews or at the amendment cap (#1288); external-actor route hardening beyond Mail (#1292); read-only session history for Codex CLI (#1169); member queue at-a-glance cards (#1413); acting on a bottleneck from the Retrospectives page (#1259); a read-only view of the server settings in force (#1280); a saved team's charter text with its scope's current plan limit (#1420); recording slot changes for retrospectives (#1455); the unattributed cost line and its reason on the live campaign page, which the Overview card already shows (#1509); and four correctness fixes (#1379, #1513, #1515, #1555).

### Added

- **The Audit page is renamed Insights and gains Retrospectives and Audit log tabs.** The existing audit log moves unchanged to its own tab, and the old `/audit` link still works. The Retrospectives tab holds the new campaign retrospectives feature (#1322). On the first start of 4.4, each existing team with a backlog milestone or a parent issue gets a campaign, and the Director can adjust its start (#1383).

- **Campaign data recorders.** Synth City records a team's campaign across its repositories (#1360). It records PR facts at merge (#1314), each Synth City merge attempt, so a merged PR is classified as merged automatically, merged outside Synth City, or unknown (#1369), completed GitHub check runs (#1308) and exhausted GitHub rate-limit windows (#1313) for the retrospective. Decision waits are recorded for plan approvals and continuation decisions (#1320), effort extensions and scope amendments (#1334), Supervisor decisions beyond the effort ceiling (#1342), and checkpoint holds and observation pauses (#1347). Unanswered Mail requests and input waits count as "waiting on someone" (#1325). Attempt windows with the waiting-on-someone and active collectors (#1446), and process collectors that split required-check time per check and review time per verifier (#1450), feed the retrospective.

- **Campaign snapshot with "where the time went", size, throughput and cost.** A campaign snapshot service builds the campaign record; every number carries its sample count, coverage and calculation version, and a short cache serves polling reads (#1393). Missing delivery history reads as unknown, never as a non-delivery (#1422). The snapshot includes a "where the time went" section: a stage engine (#1435) feeds the section in the snapshot (#1461, #1473). Item time from first dispatch to merge is broken down by size band (#1456). Throughput and before-and-after comparisons appear at change markers (#1477). The snapshot records campaign size: PRs merged, lines and files changed, team size, model and member changes, and Agent Mail messages by sender role (#1480). Cost reporting covers Claude Code spend with a dated price table (#1397), Codex spend via a Codex cost reader (#1490), and the total campaign cost with per-member coverage at calculation version 12 (#1499, #1524). CI and friction measures are recorded in the snapshot (#1478, #1487). Per-repository metrics are included (#1529).

- **Bottleneck diagnosis and starter rules.** The snapshot ranks bottlenecks in two labelled windows, the whole campaign and the last four hours (#1476). Each ranked stage carries a diagnosis: the outcome of every rule that applies, with its evidence and the kind of change it points to, or "Investigate" with the responsible actor when no rule fires (#1498). Five starter rules shipped: small correction batches waiting on a decision (rule 1, #1516), an effort limit or ceiling reached for factory reasons (rule 2, #1525), one required check dominating item time (rule 3, #1505), a flaky check (rule 4, #1498), and queue time doubling when several PRs run checks at once (rule 5, #1505).

- **Live campaign page.** A new live campaign page shows headline tiles and the top bottlenecks with their evidence (#1507, #1511), backed by a read-only snapshot route (#1503). The Overview campaign card shows campaign health (#1486) and links to the campaign's page (#1517). The page includes "where the time went" (#1518), flow and size (#1514), and CI and friction (#1522) sections. A repository picker with URL state recalculates every section for one repository (#1523, #1527), and a table compares repositories (#1540). Read-only cards show the agents' views: the latest ask of the Leader, the Supervisor and each verifier, with each reply marked as judgement (#1538). Finish readiness and the lessons frozen at the finish are exposed (#1526).

- **Campaign finish workflow.** Finishing a campaign is a Director action. A "Ready to finish" prompt appears when every member issue is done, and Finish, with confirmation, lists any issues still open, which are frozen as open (#1532). Finishing takes a final snapshot and asks the Leader, any bound Supervisor and each verifier for their views once (#1504, #1510). The campaign freezes when every view has arrived, when the Director's time limit passes (two hours by default), when no member session is live, or when the Director selects Freeze now (#1510). The page shows the finishing status, the deadline and who has answered (#1542, #1545). Freezing publishes the snapshot and the finished status in one transaction (#1504) and records the campaign's lessons (#1526). The frozen page shows the lessons and the snapshot versions, and a Director recompute appends a version on the original cutoff (#1528, #1533). Finish, Freeze now, the time limit and recompute all require the Director key.

- **Campaign asks.** The Director can ask the Leader or the Supervisor about a campaign from the campaign page; the question goes by Agent Mail and the reply comes back in its thread (#1485, #1549). Asking a verifier requires acknowledging a warning, and a pending send stops if the campaign or the recipient becomes unavailable while the Director key prompt is open (#1553, #1556). Bottleneck cards offer an Ask that carries the card's evidence (#1557). Each ask pins a snapshot version, which opens from the ask card (#1539, #1551). The Director can record an answered ask's diagnosis as a lesson (#1552). Ask polling reuses a campaign's membership read for up to 30 seconds, which reduces GitHub reads (#1548).

- **Retrospectives list page.** The Retrospectives list shows all campaigns with repository, team and status filters and grouping (#1459, #1467).

- **Dispatch by milestone and capability tier.** Work items are routed to teams by GitHub milestone (#1318). Roster slots have a capability tier, and an issue's difficulty label decides which slots may take it, at routing and at handoff (#1406). Dispatch worktrees are provisioned automatically when GitHub scope capacity grows (#1354). New dispatch branches use a public attempt number, and the dispatch binding stays private (#1402). The Director can pause new dispatch for a team while work already in flight continues, and resume it (#1401). A handoff to a busy builder is queued and reserves its target until it can proceed or its 30-minute deadline expires (#1350). Milestone waits are stamped with their repository (#1438), a returning milestone-routed issue gets a fresh work item that keeps its previous attempt (#1339), and Work and Teams show items deferred by a milestone move and issues waiting for a team (#1424). The Leader can reroute a pending initial plan to a capable builder, with an audit record (#1451).

- **Settings UI: delivery policy and scope controls.** The review hold label and effort ceiling are editable with range checks and change history (#1348). The delivery policy's required checks are editable (#1445), along with its other fields: broad checks, accepted base update, owner contact, its timers and two switches (#1449). The team Supervisor can be bound, have its grace period set or reset to the default, and be removed, with a full binding history (#1356). The merge-check wait and the two effort-extension bounds become per-scope settings with audited history (#1448). The Director manages the four amendment safety bounds, and an increase must be confirmed (#1457). The escalation reasons that permit a continuation and the roles that may give an independent verdict are configurable per scope (#1469). Team work settings can override the unanswered Mail timeout, team idle timeout and automatic GitHub summary publication (#1394), owner idle timeout and nudge grace (#1398), and wake follow-up (#1399). Scope settings are validated on save and their audit history is written in the same transaction (#1326).

- **Charter templates.** Editable charter templates for the Leader, builder and reviewer are added, each with the team rules and a reason for each, plus a docs page (#1311). Guided team setup offers the templates (#1315). The templates fill in the scope's plan limit (#1411).

- **Supervisor tools.** A shared helper module and a read-only check-in script are available for the Supervisor's own automation (#1333). The split helper splits an issue into parts; it runs dry by default and never ends the original item (#1341). A Supervisor merge audit checks whether each merged PR had an active acceptance from a current independent verifier on the merged head; it is read-only unless a flag asks it to add the review hold to an eligible open PR (#1400). A Supervisor guide is added to the documentation, and the Supervisor skill is renamed (#1470).

- **External Agent Mail actors: management and credentials.** The Director can list external Agent Mail actors and revoke, rotate or restore their credentials from Agent Mail; a new token is shown once (#1489, #1474). Issue difficulty writes now require authentication: the Leader sets difficulty from Mail, the Director and the bound Supervisor can override it, and Work shows who set it (#1444).

- **Work page improvements.** Work shows the admitted plan estimate next to the scope's plan limit (#1411). The first-plan path comparison shows which changed files are in scope, approved companions or outside scope, in Work and for the assigned verifier (#1423). Work can be filtered by owner and shows that owner's queued work in expected dispatch order (#1447). Plan-limit refusals are recorded and shown on the work item with a split suggestion (#1425). Workspace readiness and the reason an item waits for a workspace are shown on each repository scope's page, linked from Teams (#1370, #1389).

- **Dispatch and merge-gate hardening.** A scope's initial plan-size limit is enforced when a plan is submitted: an estimate above it is refused with a split suggestion (#1364). The approved first plan's file scope is enforced before automatic merge: a PR that touches files outside it, or lacks the proof, is held from automatic merge (#1371). Owners see the first-plan path check when their PR enters verification, and an audited setting can require a file list before the Leader approves an initial plan (#1381). Optional e2e runs move out of routine pull-request CI, and the time each required job waited for a runner is reported (#1373). The known-flakes registry is added, and its expiry dates are enforced in the required gates (#1375). The Leader can withdraw a queued handoff, and Teams and the Work item show its target, age and expiry (#1376).

- **Teams: workspace trust, launch observation and roster tools badge.** A member's launch reports whether its PATH includes the factory tools directory, and a new Codex session is observed without a restart (#1377). Folder trust is prepared through a restricted helper when a slot is created, duplicated or changes harness or folder (#1319, #1327); a root-controlled policy configures the helper (#1362). A ready issue whose milestone has no matching team is recorded, and the record persists across restarts (#1361). The Harnesses page and the header distinguish installed from missing harnesses, and the header alerts when the selected harness is missing (#1437). The Teams roster shows "Mail tools out of date: restart to load" on a member whose Mail tool list is stale (#1323).

- **Documentation.** A "Start here: how Synth City works" page and a glossary are added to the guide (#1427). A "Configure the factory" guide page says what to set, and in which order, after installation (#1441). "Repository scope" is defined to separate it from other meanings of "scope", and the glossary is extended (#1439). "Grooming" is replaced with "backlog refinement" in the README, the operating model and its figures (#1434).

- **CI: Playwright shards and flake registry.** End-to-end tests run across four Playwright shards behind the required check (#1324). Registered backend flake signatures and registered Playwright failure signatures are matched, so known transient failures stop blocking the gate (#1380, #1382). The required-gate tooling uses the workflow's own revision (#1330).

### Changed

- **The header tagline reads "Self-directing AI product teams"** instead of "Your local agent command centre" (#1432).

- **Overview reads team summaries every 15 seconds and refreshes them after a write.** Summaries were read every 5 seconds. They are now read every 15 seconds while the tab is visible, not at all while it is hidden, and immediately after a successful write (#1316).

- **Director actions refuse Agent Mail sessions.** Director actions and team edits require the Director key through the UI or the operator API; a request from a live Agent Mail session gets a 403 and an attributed audit record (#1312).

- **Operator writes are attributed; a shared OS user shows a warning.** Operator audit events record how the write arrived (`ui`, `api` or `mail_tool`). When the controller and the agents share an OS user, Teams and the Director key prompts warn that agents can read the Director key (#1462).

- **Campaign `Progress` on Overview shows only active campaigns.** A team's card shows while its campaign is active or finishing. Finished campaigns collapse into one "N finished campaigns" link to the team's finished work. Previously every team that had ever done work kept a card (#1443).

- **The instance badge defaults to the backend host's short name.** When `SYNTH_CITY_INSTANCE_NAME` is not set, the header badge shows the backend host's short name instead of "This machine"; a configured name still shows unchanged. The docs recommend setting the name on shared and remote factories (#1414).

- **Screen-reader timestamps are contained in the main scroller.** Overview could scroll the whole page into empty space below the content; the main scroller now contains the screen-reader timestamps (#1429).

### Fixed

- **Observation waits close and provider stalls pause the effort clock.** Owner progress and fresh native contact now close waiting observation records, and the extension check uses only the current unexpired wait. A Codex usage-limit event pauses the item's effort clock and records a provider-blocked interval (#1482).

- **Bounded recovery opens at the amendment caps.** A negative review settled after the last approved amendment (#1384) or after the amendment request cap (#1390) opens the bounded continuation route. A capped negative review of a continuation does the same, so the owner can still request a continuation under the existing budget (#1468).

- **Team coverage keeps safe observation reasons.** A completed Claude Code turn stays idle when the harness appends a validated recap, and when member activity stays unknown, the team summary shows the observer's safe reason (#1472).

- **Settled-head verification and CI warnings.** An unchanged settled head can use its accepted revision review, and a stale "unreadable CI" warning clears on a readable check run or a verified head change; the work item shows only its own warnings (#1452).

- **Quiet unassigned members no longer block team coverage.** A live, unassigned member whose activity is stale now counts as idle for team-summary coverage instead of leaving verifier coverage unknown (#1335).

- **Issues are closed after verified factory merges.** After Synth City records a merged code delivery in an auto-merge scope, it closes the linked issue once it has verified the merge evidence (#1343).

- **Fresh progress on long Codex turns is observed.** When a Codex turn started outside the bounded rollout read, recent progress events from the verified process now keep delivery coverage complete (#1388).

- **The last complete campaign backlog is retained on Overview.** During a due refresh or a failed poll, Overview keeps the last complete backlog for up to three poll intervals and shows when it was observed (#1396).

- **GitHub campaign pagination handles multi-page backlogs.** Overview now follows GitHub's next-page links for a campaign backlog that spans several pages, and a refused link records a reason (#1442).

- **Cost reader attribution handles shared project folders.** When two workspaces share one Claude Code project folder, each transcript is attributed to the workspace it ran in, and a folder that cannot be listed is reported as a coverage gap (#1440).

- **Campaign asks are read from the registered route.** The campaign page read asks from `factory/campaigns/{id}/asks`, which does not exist; it now reads the registered `/api/v1/agent-teams/campaigns/{id}/asks` route (#1546).

- **Approvals without a plan estimate get the scope ceiling as their limit.** An initial plan approved without an estimate stored no effort limit, so the item was outside effort enforcement and the Leader's extensions were refused. It now takes the scope's `max_item_effort_minutes` in effect at approval as its limit; the estimate stays empty (#1378).

- **A timed-out native observation no longer rolls back its dispatch poll.** The timed read runs in its own session, so the poll keeps its staged work (#1463).

- **Teams can be deleted once their work is terminal.** Team deletion is allowed once the team's work and revisions are terminal, and stale revisions left on merged, completed or cancelled items are repaired at startup (#1307).

## [4.3.0] - 2026-11-18

Albiex Synth City 4.3.0 is a correctness release: it makes existing features work as they say. The factory now observes long Codex turns and split Claude Code replies, so team coverage and merge guards stop stalling; stopped work can be ended as deferred or superseded; the merge guard ignores other items' problems; GitHub rate limits are reported and backed off; and the harness pages say whose data they read. It also completes the OpenCode runtime-kit teardown and the Antigravity fail-closed checks, and verifies Muse first-session discovery across users.

**Not in this release (planned for 4.4):** routing work between teams by milestone; capability-aware routing; workspace provisioning that makes a new slot work on first launch; campaign retrospectives in Insights; TypeScript 7 and mcp 2.3. The Antigravity Agent Mail gate stays closed: `agy` still doesn't declare `call_mcp_tool` to the model (verified in #994).

### Added

- **A member that doesn't react to a wake is woken once more, and the Leader and the Supervisor are told if it still doesn't.** A delivered wake with no observed activity gets one re-wake, never a second. If the re-wake also gets no activity, the Leader and the Supervisor each receive one notice naming the member and its work item (#1059, #1060).
- **Provider refusals are recognised and shown.** A Codex pane showing a provider refusal or content-filter notice is recorded as a blocked state on the member. The Leader and the Supervisor are notified once, and Teams shows "Blocked: provider refusal" on the member card (#1062, #1091, #1092, #1064).
- **A stopped work item can be ended as deferred or superseded.** The operator route (`POST /agent-teams/presets/{id}/work-items/{id}/end-stopped`) and the Leader's Mail tool `synth_city_leader_end_stopped` end an item with outcome `deferred` (naming the target milestone) or `superseded` (naming the delivering PR). It releases a verified clean workspace and clears the item's attention. A PR's final hold guard now ignores attention that belongs to other work items (#1219).

### Changed

- **Sessions, Usage, Context and Plans read the harness user's data, and say whose.** The four pages are scoped to the selected harness user, name the user and folder they read, and tell unreadable data apart from empty data (#1065, #1066, #1067).
- **The harness pages tell the truth about the agent user's install.** Claude Code's version is the agent user's, not the controller's; a missing CLI reads as "not installed" on both the Harnesses list and its pages; Memory has no project scope when no project is chosen; the project selector lists only the current harness's members' folders (#1068, #1069, #1070).
- **Codex session history is shown as not available yet,** and harness names and "Director key" wording are consistent across pages (#1165).
- **Agent Mail asks for the Director key when it's needed,** instead of reporting Agent Mail as uninstalled or opening the dialog on load.
- **Help text names "the backend environment file"** and links to the Installation guide, instead of the source path `backend/.env`.
- **Dependencies:** FastAPI 0.162 with Starlette 1.10 (#1160); jsdom 31 and `@testing-library/jest-dom` 7 (#1158); `actions/upload-artifact` and `actions/setup-python` v7 (#1157); a batch of minor and patch upgrades (#1058).
- **A Leader's extension request beyond the scope ceiling now reaches the Supervisor.** The request is still refused with `extension_exceeds_ceiling`. While the attempt is live (`dispatched` or `verifying`) and the team has a bound Supervisor, the factory also sends one "Effort ceiling reached" notice per item and attempt, which only the bound Supervisor's inbox shows. It names the request and the room left and grants no extension. Other refusals send nothing. The delivery policy text, the delivery practices and the extension tool's description now say the Leader extends within the scope ceiling and the Supervisor decides beyond it, instead of "ask the operator at the limit" ([#1102](https://github.com/albiexai/synth-city/issues/1102), split from [#1040](https://github.com/albiexai/synth-city/issues/1040)).
- **The Leader may extend an item's effort limit again, up to the scope ceiling, including while its PR is under review.** Each step is still at most the per-step cap (the smaller of 30 minutes and 25 percent of the original limit), and the limit plus all extensions may not pass `max_item_effort_minutes`. A step beyond the ceiling is refused with its own code, `extension_exceeds_ceiling`, naming the room left; `effort_extension_already_used` is gone. An extension is now accepted while the item is `verifying`. Before, every extension for a review correction was refused as `effort_extension_stale`, which is why two live extensions on #1059 needed the Supervisor. The item's effort view reports the room for the next step in `extension_cap_minutes`, which is no longer 0 after the first extension. The limit notice and the tool description say the Leader may extend again up to the ceiling. Each step keeps its own `effort_extension` audit event ([#1101](https://github.com/albiexai/synth-city/issues/1101), split from [#1040](https://github.com/albiexai/synth-city/issues/1040)).
- **The Leader's effort-limit extension states the total it saw and the evidence for it.** `synth_city_extend_effort_limit` now requires `expected_extension_minutes`, the extension total the Leader read in the item's effort (0 before any extension), and `evidence`, the work so far that supports the extension. A call whose total is no longer the recorded one is refused with `effort_extension_total_changed` and grants nothing, so a repeated or concurrent call never extends twice; before, a repeat with the same minutes returned the earlier result. Each granted extension records one `effort_extension` audit event with its reason and evidence. The one-extension rule and the per-step cap are unchanged ([#1100](https://github.com/albiexai/synth-city/issues/1100), split from [#1040](https://github.com/albiexai/synth-city/issues/1040)).
- **Running the frontend tests needs Node.js 22.22.2 or later in the 22 line, 24.15 or later in the 24 line, or 26 and later.** The test toolchain now uses jsdom 31 and `@testing-library/jest-dom` 7. Node.js 23 and 25 are not supported for the tests. `scripts/install.sh` still checks only for Node.js 22.12 or later, and that check is unchanged.

### Fixed

- **A Codex member in a long turn reads "working", not "unknown".** When a turn's start was more than 1 MiB back in its rollout log, the member read unknown, which made team coverage incomplete and stalled every merge guard. Synth City now reads earlier parts of the log, within an 8 MiB bound (#1201).
- **A Claude Code member that finished its turn reads "idle".** A final message written as several rows (thinking, then text) read as an unconfirmed completion (#1205).
- **The Autonomy tab shows a team's full work item count,** and its notification counter and the Audit coverage wording are correct (#1057).
- **Overview's Repository and Assigned-harness filters apply to Needs you, Progress and Teams,** including remaining work and next actors (#1141, #1142).
- **Team reads wait until the scope names are confirmed,** so the Overview no longer requests team summaries for an unknown scope (#1207).
- **The Work page shows the owner's agent status** when its session isn't bound to a verified pane, instead of a bare "unknown session" (#1073).
- **The Work and Repositories tables stay inside their box at 390 px** (#1166, #1230).
- **Detach removes a pane from the watch grid** and updates the watch count.
- **Backup URLs, unknown routes and Audit filters work,** and a missing asset returns a real 404 instead of a stale UI shell.
- **V1 can record a verdict on a submitted continuation revision** (no more 409 `amendment_context_unavailable`) (#1217).
- **The Leader can reject a pending initial plan on an escalated item** (#1190).
- **Antigravity native reads are bounded,** and activity needs overlapping snapshots; unseen screens and records fail closed (#1021, #1215).
- **The OpenCode runtime kit runs in its own PID namespace,** so `down` ends every process it started (#1018).
- **CI:** a failed-jobs rerun now passes the backend gate, because the gate uses the newest attempt's shard results (#1199); backend shards are rebalanced (#1029).
- **Completed work can release a clean workspace after its PR is closed unmerged.** The workspace HEAD must match the recorded PR's pushed head, branch and source repository. The Leader can read the exact lease identity before requesting release ([#1123](https://github.com/albiexai/synth-city/issues/1123)).
- **Concurrent Leader cancellation requests can finish when SQLite locks the owner notice.** The cancellation commits once. A bounded retry refreshes the cancellation context and settles the same keyed notice, so the caller that cancelled the revision can report success and the duplicate can report a replay. Owner and Supervisor notices each remain unique ([#1208](https://github.com/albiexai/synth-city/issues/1208)).
- **Guided repository setup can configure automatic merge.** Choosing automatic merge creates an enabled verifier for a new team or requires one for an existing team, and sets a daily cap of five. Repositories flags automatic scopes whose teams lack an enabled verifier separate from the Leader ([#1112](https://github.com/albiexai/synth-city/issues/1112)).
- **Teams explains why a coverage read is incomplete.** The summary shows safe source reasons and identifies an affected slot or work item when known. It distinguishes a session that needs a restart in resume mode from a temporary activity gap. The bounded unanswered-request read distinguishes timeouts, changing inputs and changed recipient bindings. A fresh summary leaves time for one hold-label operation. ([#1192](https://github.com/albiexai/synth-city/issues/1192))
- **Work progress, retry and Needs you agree on who acts next for a stopped attempt.** Safety HOLD and explicit operator recovery still take priority. During an ordinary intake pause, a retryable escalation points to the Leader. Needs you shows operator-owned stops and checkpoints. The protected actions keep their existing authorization and eligibility checks ([#1131](https://github.com/albiexai/synth-city/issues/1131)).
- **The factory backs off when its GitHub REST quota is exhausted.** Requests using the same polling credential pause until the reset or retry time. Operations health and repository scope reads show the remaining quota. The health endpoint and work item notes report `github_rate_limited` during a cooldown. Permission failures retain their auth diagnosis ([#1197](https://github.com/albiexai/synth-city/issues/1197)).
- **Overview › Needs you shows why an attempt escalated.** The inspection row shows the work item's known escalation reason even when its issue instructions are pending. When no known reason is available, the row keeps its existing detail and work-item link. The active factory contract schema is regenerated in both fixture copies ([#1140](https://github.com/albiexai/synth-city/issues/1140)).
- **A paused team with nothing left to do no longer raises "Supervisor check-in overdue".** The attention came from the check-in clock alone, so a paused team whose items were all done (deck-website-plan) still showed it in Overview › Needs you and on its team card. It is now suppressed while the team is paused and has no unfinished item in any of its scopes, whatever filter the summary is read with; the supervisor status itself still reads late or absent, and the operator read and the check-in result follow the same rule ([#1132](https://github.com/albiexai/synth-city/issues/1132)).
- **Escalated and failed items no longer show "State needs inspection" in the factory views.** The projection's list of known escalation reasons was stale (`ack_timeout`, `owner_idle`, `owner_unavailable` rather than the dispatcher's `leader_ack_timeout`, `owner_idle_timeout` and the rest), so most real reasons projected the waiting reason code `unknown`. The list is now the dispatcher's `ESCALATION_REASONS`, and every escalated or failed item maps to `abandoned_by_operator` or `attempt_escalated`; a missing or unrecognized reason gets the same fixed code and is never shown. The active v1-p04 contract fixtures are regenerated with `scripts/factory-fixtures.py` (P01 v1 is unchanged) ([#1181](https://github.com/albiexai/synth-city/issues/1181), part b of [#1139](https://github.com/albiexai/synth-city/issues/1139)).
- **An ended revision's prohibitions no longer look binding.** After WI286's PR merged, the owner context still showed its completed revision's `prohibited_actions` (including `release_workspace`) with nothing saying they no longer applied, so the workspace stayed leased and other items queued. Every revision response now carries `prohibitions_in_force`, true only while the revision is active or submitted; the owner context shows an ended revision with no prohibitions (the recorded terms stay in the revision history); and the guidance says an ended revision's prohibited actions no longer apply and releasing a merged item's workspace is never prohibited ([#1185](https://github.com/albiexai/synth-city/issues/1185)).
- **An escalated item is never left without a reason code.** Ending a revision returns the attempt to escalation with the revision's originating reason, and a scope amendment stores that as an empty string, so a handoff that superseded an active amendment left the item escalated with no reason, which the auto-merge note then showed as `unknown`. The new `restored_escalation_reason` falls back to `plan_blocked` (the attempt needs a fresh bounded proposal, as the Leader-cancel path already says), and a legacy empty row is named `escalation_reason_missing`. A static test keeps every escalation-reason write to a known code. The factory projection's stale reason list is [#1181](https://github.com/albiexai/synth-city/issues/1181) ([#1139](https://github.com/albiexai/synth-city/issues/1139), part a).
- **An escalated item whose revision was cancelled now settles when its PR merges at an accepted head.** The escalated-merge settlement (#1079, #1080) considered only active, submitted or exhausted revisions, so an item whose current revision had been superseded (cancelled through the Leader's tool) stayed escalated after its PR merged, and kept its workspace leased (WI233, PR #1152). A superseded revision has no submitted head, so it settles only when the merged head has an active acceptance for the same attempt and PR; the revision stays superseded ([#1164](https://github.com/albiexai/synth-city/issues/1164)).
- **A scope amendment that leaves out approved paths is refused when it is proposed, not at completion.** An amendment that named only its new path dropped the approved plan's paths, so completion later refused the work on them with `continuation_paths_out_of_scope` (#1055). An amendment now names its whole effective path set; an approved path it deliberately drops goes in the new optional `withdrawn_paths` of `synth_city_request_scope_amendment`. Otherwise the request is refused before anything is stored (`amendment_base_paths_omitted`, or `amendment_withdrawn_paths_invalid` for a wrong withdrawal). Completion still checks the allowed paths literally, so existing revisions and their withdrawals keep their meaning ([#1154](https://github.com/albiexai/synth-city/issues/1154), Supervisor option A).
- **The CI-watch capture no longer crashes on objects a rollback expired.** During verification, `github_ci_watch_service.capture` read `scope.preset_id` from the poll's scope after an earlier rollback in the same session had expired it, a synchronous lazy load in async code that raised `MissingGreenlet`. Capture now reloads only the expired attributes of the item and scope first (pending changes stay), so its callers' following reads work too; an expired object that is no longer in the session gets no watch instead of a lazy load. The team is read through the freshly loaded scope ([#1150](https://github.com/albiexai/synth-city/issues/1150), split from [#1144](https://github.com/albiexai/synth-city/issues/1144)).
- **Less write contention on the factory database.** Reading agent status (the Live sessions page's `GET /agent-bridge/sessions` and Mail status reads) no longer writes input-wait state; the poll and the team activity view still record it. SQLite's busy timeout is 15 s instead of 5 s, and a busy or locked error that outlasts it (any SQLite busy or locked code, including a shared-cache table lock) answers `503` with `Retry-After: 1` (`database_busy`) instead of a `500`. The controller's checkpoint backup copies 1024 pages at a time, releasing its read lock between steps; if writes keep restarting it, it stops after 20 steps without progress and removes the partial copy ([#1149](https://github.com/albiexai/synth-city/issues/1149), split from [#1144](https://github.com/albiexai/synth-city/issues/1144)).
- **A caught database failure in the poll no longer poisons the rest of the run.** About two dozen broad `except` blocks in the dispatch, watcher, verification, coordination and wake follow-up services logged a failure and kept using the same session. After a `database is locked` error or a failed flush, the session needed a rollback, so the next statement raised `PendingRollbackError` and the whole repository run rolled back (10 rolled-back polls seen live on 2026-11-17). Each of them now calls `recover_session`, which rolls the session back whenever it cannot be reused (any database error, or an inactive transaction) and keeps the stage's staged writes for a non-database failure such as a notification's HTTP error; a rollback that fails propagates. After a rollback it reloads the objects the session still holds, so the caller never reads an expired attribute (`MissingGreenlet`), and it runs first in every handler. A static test keeps new handlers from skipping it or placing it later. A poll failure finding, including one in the recovery-only loop, now names the stage that failed ([#1148](https://github.com/albiexai/synth-city/issues/1148), split from [#1144](https://github.com/albiexai/synth-city/issues/1144)).
- **A member's Mail tools are marked stale when a tool's parameters change, not only when tools are added or removed.** The catalog fingerprint a session reports, and the one the backend expects, covered tool names only. When #1100 added required parameters to `synth_city_extend_effort_limit` under the same name, a session started before the upgrade was still judged current, and its extension requests were refused (`extension_evidence_required`) with no hint to reload. The fingerprint now covers each public tool's input schema, computed the same way in the shim and the backend; the backend reads a committed snapshot (`backend/app/services/tool_catalog_schemas.json`, regenerated with `scripts/tool-catalog-schemas.py --write`) that a drift test keeps equal to the shim. The provider upgrade's shim check also compares the schemas. **Upgrade note:** after this change is deployed, every running member session shows a stale tool catalog once, until it is restarted in resume mode ([#1146](https://github.com/albiexai/synth-city/issues/1146)).
- **A finished team's remaining work no longer flips between known and unknown on repeated reads.** The team summary counted remaining work as known only when the whole summary was complete, including the human-action observation, which goes stale 120 seconds after a scope's last coordination poll. A paused team is polled only now and then, so a finished team's remaining work alternated between known (0) and unknown across reads seconds apart. Remaining work now depends only on what it is computed from: the unfinished items, their reports and an unchanged snapshot. A missing or expired item report, or a change during the read, still makes it unknown. Stale human-action, native or pause observations are still reported through `coverage_complete` ([#1107](https://github.com/albiexai/synth-city/issues/1107), split from [#1041](https://github.com/albiexai/synth-city/issues/1041)).
- **Campaign Progress counts escalated and failed items as needing attention, not as under way.** Progress listed an escalated item under "Under way" ("waiting for you") while the tiles counted it as needing attention, and a failed item landed in no Progress bucket at all. Both now count in a new "Needs attention" figure: in the campaign's totals, as an amber part of the bar and its label, and as a line with a link to Work filtered by the team and the attention category. Every item is in exactly one bucket, and the tiles and Progress share one definition (escalated or failed). `TeamCampaignSummary` gains `attention_count`; a response without it reads as none needing attention. The frozen factory contract schema is regenerated in both lanes ([#1129](https://github.com/albiexai/synth-city/issues/1129), split from [#1042](https://github.com/albiexai/synth-city/issues/1042)).
- **Every view uses one definition of a done work item: merged or completed.** Campaign Progress counted an item as done only when it was merged into the scope's current base branch, so a completed item, or a merge into another branch, fell into no campaign bucket at all (seen live: 13 of 13 done where the team had 14 finished items). The Finished tile, Work, work-item progress and the team summary's remaining work already counted merged and completed. All five now share one definition, and Campaign Progress counts every done item. A merge into another branch is counted as done and also reported in the new `done_on_other_branch_count`, so it stays visible; only a recorded base that differs counts there, so older merges without a recorded base are done but not claimed as another branch. Campaign Progress still counts only the team's campaign backlog while the Finished tile counts every item, so their totals can differ by population. The frozen factory contract schema is regenerated in both lanes ([#1106](https://github.com/albiexai/synth-city/issues/1106), split from [#1041](https://github.com/albiexai/synth-city/issues/1041)).
- **A superseded check run with an inconsistent status no longer blocks settlement when its re-run is green.** The check observer read every check run for the head, superseded attempts included, and applied the strict #1007 state check to each one before deciding which counted. A superseded attempt's row that GitHub left `in_progress` with conclusion `success` therefore refused the whole observation with `invalid_execution_state`, so accepted-revision settlement stayed blocked although every required check's latest run was green (seen on PR #1121, merged by hand as a recovery). The strict check now applies to the rows that count: the latest row of another application, and the current attempt's jobs that their Actions checks must equal. A superseded Actions row must still be proven to belong to an older attempt, and an inconsistent current run is still refused ([#1125](https://github.com/albiexai/synth-city/issues/1125)).
- **Overview counts a paused repository's blocked intake, as the Repositories page does.** Overview counted a paused repository (its scope switched off or its team's automation paused) only as paused and never evaluated its intake, so Automation details said "0 blocked" while the Repositories page showed every repository of a paused team as intake blocked (`team_paused`). Overview now evaluates intake for every repository, so its ready, blocked and not-known counts add up to the repositories set up and match the Repositories page. The paused and switched-on counts and the GitHub check freshness counts are unchanged. The Repositories header's "need attention" count shows the same blocked number, so it now includes paused repositories. The frozen factory contract fixture `overview.json` is regenerated in both lanes ([#1104](https://github.com/albiexai/synth-city/issues/1104), split from [#1041](https://github.com/albiexai/synth-city/issues/1041)).
- **Ready issues are dispatched in priority order even when an owner slot frees during a poll.** A poll ranks the waiting issues once and then checks each one's owner slot in turn. When the slot freed partway through, the next issue checked took it, so a newer, higher-numbered issue could start ahead of older, lower-numbered ones in the same lane (seen live: `priority:38` ahead of `priority:11`). A slot found busy for a higher-ranked issue now stays reserved for the rest of that poll, and the next poll gives it to the top-ranked issue; other slots are not held up ([#1081](https://github.com/albiexai/synth-city/issues/1081)).
- **Companion paths no longer use up a scope amendment's path limit.** The tests, fixtures, docs and generated contracts the checked-in companion map adds to a request were counted against the scope's path limit and an amendment's added-path cap, so a correction batch could be refused for path count only because of them (in v4.2 a scope's limits were raised by hand). Named paths keep the scope's limit; companions now have their own bound of 32 per request, counted only when the amendment's digest-verified trailer records them. Preflight and submission agree ([#1039](https://github.com/albiexai/synth-city/issues/1039)).
- **Automatic merge refuses a head with a failed commit status, not only failed check runs.** The merge gate waited for pending commit statuses but judged green from check runs alone, so a commit status that finished as failure or error could be merged on the ordinary path, the settled-revision promotion and the superseded-revision promotion. Every path now refuses it, a failed aggregate whose contexts are not listed fails closed, and the work item note names the failed status. Pending statuses are still waited for ([#1076](https://github.com/albiexai/synth-city/issues/1076)).
- **A verifying work item on a completed revision is no longer skipped forever after its PR merges.** When the current revision was completed but did not have the shape of a positive settlement (for example no completion time), the poll logged the item as inconsistent and skipped it on every poll, so its merged PR was never read. The poll now settles such a merge under the existing fences: at the submitted head or a head the reviewer accepted the item is merged and the revision keeps its completed history; any other head escalates for the operator. The stuck-item findings for a skipped item and for an item still verifying after its merge then clear on their own ([#1080](https://github.com/albiexai/synth-city/issues/1080), split from [#1038](https://github.com/albiexai/synth-city/issues/1038)).
- **An escalated work item whose PR merged now settles even when its revision wasn't submitted.** The escalated-merge reconciler saw only a submitted revision and hid exhausted ones, so an item escalated with an active or exhausted revision (for example after `continuation_revision_exhausted`) stayed escalated with a merged PR. It now settles under the same fences when the merged head is the submitted head or one the reviewer accepted: an active or submitted revision completes, and an exhausted revision stays exhausted. Any other merged head stays escalated for the operator, and a pending approval or handoff still blocks settlement. The settlement records the shared `merged_settlement` audit event ([#1079](https://github.com/albiexai/synth-city/issues/1079), split from [#1038](https://github.com/albiexai/synth-city/issues/1038)).
- **A dispatched work item whose PR merged while its revision was still active now settles.** The poll skipped such an item without reading its PR, so it stayed `dispatched` after the merge. The poll now reads the PR and, when it merged at a head the reviewer accepted, completes the revision and marks the item merged under the existing settlement fences. A merged head that nobody submitted or accepted still escalates for the operator. Every fenced settlement of a merged PR now records one `merged_settlement` audit event that names the state it settled from ([#1078](https://github.com/albiexai/synth-city/issues/1078), split from [#1038](https://github.com/albiexai/synth-city/issues/1038)).
- **A base update no longer counts as scope growth when a revision completes.** After GitHub's **Update branch** on a PR, `continuation_completed` returned `continuation_paths_out_of_scope` for every file the base merge brought in. Completion now counts an outside path only when the PR's own diff changes it, compared with its merge base with the current base; an outside edit in the PR is still refused, and an unreadable merge base is inconclusive. The Supervised factory playbook describes the update-branch route for attempts whose policy disables accepted base updates ([#1030](https://github.com/albiexai/synth-city/issues/1030)).
- **An accepted PR is no longer left for a human by a cause that has cleared.** A PR that fell back to human merge because of the daily cap, or because checks stalled, goes back to the automatic merge path once usage is below the cap or the same head's checks have finished green; every merge gate still applies. A check run again later on the same head no longer counts the earlier wait, so it no longer reports a false 60-minute stall ([#1037](https://github.com/albiexai/synth-city/issues/1037)).

## [4.2.0] - 2026-11-17

Albiex Synth City 4.2.0 makes the factory explain itself and gives the Leader standard ways to recover. The factory now reports stuck work items, silent background failures and automatic merges that did not run. Owners can check a request before they submit it. Work items record an effort limit, and the Leader has three standard recoveries. Claude Code members can't edit files while an unread stop or hold message waits. The backend CI suite runs as four parallel shards. This release also adds the Antigravity CLI provider, but Antigravity members can't yet be launched in a team.

**Not in this release (planned for 4.3):** live runtime checks for OpenCode 2 members; the Antigravity CLI screen fallback, wider activity classification and cross-user proof; the Mail tool-list roster badge and live notification; the access path on the remaining operator routes; CI shard rebalancing for a steady 10-minute backend check; the continuation scope check after a base update; campaign retrospectives in Insights; installation health; Agent Mail tool calls through `agy` ([#994](https://github.com/albiexai/synth-city/issues/994)); the dispatch nonce in branch names and publication URLs ([#1000](https://github.com/albiexai/synth-city/issues/1000)).

### Added

- **Antigravity CLI members (provider `antigravity-cli`, binary `agy`), not yet launchable in a team.** Synth City builds the `agy` launch and resume commands. A resume uses `agy --conversation <id> -i <prompt>` and keeps the member's bootstrap prompt. Before a team launch, Synth City adds the workspace to `trustedWorkspaces` in the agent user's Antigravity settings. Antigravity CLI appears in the provider lists, the team slot select, repository setup, Live sessions (a new session, or a resume by the exact conversation id) and the factory filters, with model and reasoning-effort options. See [Harnesses](https://albiex.org/docs/features/harnesses) ([#734](https://github.com/albiexai/synth-city/issues/734), [PR #950](https://github.com/albiexai/synth-city/pull/950), [#735](https://github.com/albiexai/synth-city/issues/735), [PR #954](https://github.com/albiexai/synth-city/pull/954), [#952](https://github.com/albiexai/synth-city/issues/952), [PR #973](https://github.com/albiexai/synth-city/pull/973), [#738](https://github.com/albiexai/synth-city/issues/738), [PR #989](https://github.com/albiexai/synth-city/pull/989), [#981](https://github.com/albiexai/synth-city/issues/981), [PR #1024](https://github.com/albiexai/synth-city/pull/1024)).
- **Agent Mail setup, readiness gates, read-only observation and a team guard for Antigravity CLI.** **Set up** and **Remove** on the Antigravity CLI harness page manage the Mail server (under the key `synth-city-mail`, so every tool name stays valid for `agy`) and three hook groups. For a team member, the hook denies `agy`'s question tool, even when Synth City can't be reached. Team readiness stays blocked for two reasons. First, Mail tool calls through `agy` aren't proven: in an isolated run, `call_mcp_tool` was not declared to the model. Second, the agent user must complete `agy`'s own onboarding; Synth City reads that signal read-only and never accepts the terms. The observer classifies only the activity shapes seen on `agy` 1.5.9 and reports everything else as unknown. An open question it observes is escalated to the Supervisor once. The team supervisor's guard fails closed on any Antigravity record shape it hasn't seen before. No team-member run and no real-model trial was done ([#736](https://github.com/albiexai/synth-city/issues/736), [PR #975](https://github.com/albiexai/synth-city/pull/975), [#991](https://github.com/albiexai/synth-city/issues/991), [PR #996](https://github.com/albiexai/synth-city/pull/996), [#992](https://github.com/albiexai/synth-city/issues/992), [PR #1001](https://github.com/albiexai/synth-city/pull/1001), [#993](https://github.com/albiexai/synth-city/issues/993), [PR #1004](https://github.com/albiexai/synth-city/pull/1004), [#995](https://github.com/albiexai/synth-city/issues/995), [PR #1005](https://github.com/albiexai/synth-city/pull/1005), [#737](https://github.com/albiexai/synth-city/issues/737), [PR #983](https://github.com/albiexai/synth-city/pull/983), [#984](https://github.com/albiexai/synth-city/issues/984), [PR #1020](https://github.com/albiexai/synth-city/pull/1020)).
- **Claude Code members can't edit while an unread stop or hold message waits.** The managed `PreToolUse` hook now asks Synth City before `Edit`, `Write`, `MultiEdit`, `NotebookEdit` and Mail tools that change state. While the member has an unread stop, hold or decision message from its Leader, its bound Supervisor or Synth City, the call is refused with a reason that names only the message id. Reading the inbox lifts the refusal, and read-only tools are never refused. If Synth City can't be reached, the call is allowed and the hook prints a warning. Installing again upgrades an older hook. Other harnesses aren't guarded ([#930](https://github.com/albiexai/synth-city/issues/930), [PR #951](https://github.com/albiexai/synth-city/pull/951)).
- **Check a request before submitting it.** The new owner-only tool `synth_city_preflight_request` checks a plan, scope-amendment or continuation request. It returns every mechanical problem at once, each with a code, a field and a message, and it writes nothing. A request that passes is not refused later for these rules, because submitting runs the same checks ([#937](https://github.com/albiexai/synth-city/issues/937), [PR #955](https://github.com/albiexai/synth-city/pull/955)).
- **A work item records its effort limit, notifies at the limit, and allows one Leader extension.** An approved plan's estimate becomes the item's effort limit. The new per-scope setting `max_item_effort_minutes` (default 120) is the ceiling; an estimate above it is refused. When the advisory elapsed working time reaches the limit, the Leader and the owner each get one notice. The limit stops nothing. With the new tool `synth_city_extend_effort_limit`, the Leader can extend the limit once ([#938](https://github.com/albiexai/synth-city/issues/938), [PR #967](https://github.com/albiexai/synth-city/pull/967)).
- **The factory reports stuck work items and silent background failures.** Four detectors open a finding while the condition lasts and close it when it clears: a merged item still verifying, a skipped item, a missing admission and a rolled-back poll. Each finding sends the Supervisor one notice. `/api/v1/health` reports `health`, `reasons` and `open_findings`, and `GET /api/v1/health/findings` lists the findings. The Overview shows a read-only "Needs a look: operations" card. See [Autonomous GitHub dispatch](https://albiex.org/docs/autonomy) ([#941](https://github.com/albiexai/synth-city/issues/941), [PR #956](https://github.com/albiexai/synth-city/pull/956)).
- **Automatic merge says why it did not run.** An accepted, ready, unheld PR that isn't merged because the daily cap was reached, or because its item was escalated, gets a reason in the work-item note. The Leader and the bound Supervisor each get one notice. The repository settings page shows "n of N in the last 24 hours" next to the per-scope cap. An item escalated only because of a completed diagnostic revision goes back to the normal automatic-merge gates. See [Autonomous GitHub dispatch](https://albiex.org/docs/autonomy) ([#939](https://github.com/albiexai/synth-city/issues/939), [PR #953](https://github.com/albiexai/synth-city/pull/953)).
- **A generated review-summary comment from recorded facts (first part of #940).** Synth City can render the Human review summary and the Work remaining block from recorded facts, and publish them as one PR comment that it owns. It never edits a PR or issue body. Publishing is off by default (`github_publish_summaries_enabled`). The Leader tools `synth_city_render_pull_summary` and `synth_city_publish_pull_summary` also work for PRs that Synth City doesn't track. Whether the GitHub App token can comment hasn't been checked live ([#940](https://github.com/albiexai/synth-city/issues/940), [PR #974](https://github.com/albiexai/synth-city/pull/974)).
- **Leader recovery.** The Leader can cancel a revision, finalize a merged item or release a clean workspace with `synth_city_leader_cancel_revision`, `synth_city_leader_finalize_merged` and `synth_city_leader_release_workspace`. Each recovery records an audit fact and sends the Supervisor one notice, and stops if a HOLD arrives while it is checking. A release records that it has started before it does anything outside Synth City. If the credential revocation may have run, a corrected request needs a new operation id ([#997](https://github.com/albiexai/synth-city/issues/997), [PR #1009](https://github.com/albiexai/synth-city/pull/1009), [#998](https://github.com/albiexai/synth-city/issues/998), [PR #1019](https://github.com/albiexai/synth-city/pull/1019)).
- **An authenticated route to the review binding, for the reviewer only.** `GET /github-work-items/{id}/review-binding` and the Mail tool `synth_city_get_review_binding` return the attempt binding a reviewer needs to record a head or revision review. Only the team's current verifier, or the reviewer named on the required-check watch for the PR's exact current head, may read it. Everyone else gets 403. The binding is private and must not be published ([#999](https://github.com/albiexai/synth-city/issues/999), [PR #1027](https://github.com/albiexai/synth-city/pull/1027)).
- **Isolated runtime kit: crash, relaunch and teardown.** `crash --role cli` stops only the recorded CLI, and `relaunch` resumes the exact saved OpenCode session after a crash. `down` now also stops processes in a kit service's own process group; any other unrecorded process still makes it refuse. A recorded kit run with OpenCode 2.2.7 and a stub model showed that the question tool is not available to the member. Teardown of a real OpenCode member is not yet covered. See the [isolated runtime kit guide](https://albiex.org/docs/guide/isolated-runtime-kit) ([#947](https://github.com/albiexai/synth-city/issues/947), [PR #961](https://github.com/albiexai/synth-city/pull/961), [#1010](https://github.com/albiexai/synth-city/issues/1010), [PR #1012](https://github.com/albiexai/synth-city/pull/1012), [#963](https://github.com/albiexai/synth-city/issues/963), [PR #1017](https://github.com/albiexai/synth-city/pull/1017)).
- **A settings change now records how it was made (#945, first part).** An audit event for a team settings change on `PATCH /api/v1/agent-teams/presets/{id}` stores `via`: `mail_tool` (a Mail session the server validated), `ui` or `api` (labels from the browser Origin header, not proof of the caller). A Mail session token that is unknown, closed or stale does not refuse the write; the event is recorded as unattributed with `session_invalid`. A campaign change on that route now records an event too, and the audit service can record an `external_actor` by actor id. The other operator routes follow in #1025 ([#945](https://github.com/albiexai/synth-city/issues/945)).
- **The team view flags members whose Mail tool list is out of date (first part of #960).** The Mail server reports a digest of the tools each session started with, and each member's status now carries `tool_catalog_state` (`current`, `stale` or `unknown`) judged over its connected sessions, with the reason "tool catalog stale: restart in resume mode" when stale. It is a display fact only and changes no wake, delivery or approval rule; restart a stale member in resume mode to load the new list. The roster badge and the `tools/list_changed` notification are separate follow-ups ([#960](https://github.com/albiexai/synth-city/issues/960)).

### Changed

- **The backend CI suite runs as four parallel shards behind the required check.** Each shard runs whole test files. The gate job keeps the required name `Full backend regression tests`, and fails unless every shard succeeded and every collected test ran exactly once. Two hosted runs took 10 min 14 s and 6 min 49 s, down from 21.6 to 28.5 minutes ([#959](https://github.com/albiexai/synth-city/issues/959), [PR #1011](https://github.com/albiexai/synth-city/pull/1011), [#1013](https://github.com/albiexai/synth-city/issues/1013), [PR #1028](https://github.com/albiexai/synth-city/pull/1028)).
- **The docs changelog page is generated from `CHANGELOG.md`.** It now lists every released version, newest first, and a check fails if the page and `CHANGELOG.md` drift apart ([#935](https://github.com/albiexai/synth-city/issues/935), [PR #949](https://github.com/albiexai/synth-city/pull/949)).

### Fixed

- **An item with a settled, accepted revision is promoted and merged automatically.** A `verifying` item whose revision was settled positively, and whose open PR head the reviewer accepted with green required checks, now goes through the normal merge gates and merge policy. When it can't be promoted, the item shows "Settled revision not promoted:" followed by the reason ([#957](https://github.com/albiexai/synth-city/issues/957), [PR #962](https://github.com/albiexai/synth-city/pull/962)).
- **A merged or closed item gets its remaining-work context after its workspace is released.** The Leader can again prepare the Remaining, Estimate and Next lines, built from the recorded verified head. The report context and the published marker carry a public `generation` reference instead of the dispatch nonce ([#976](https://github.com/albiexai/synth-city/issues/976), [PR #986](https://github.com/albiexai/synth-city/pull/986)).
- **Muse Code members are observed more reliably.** A member that runs as another OS user is now observed from its own process's data folder. An unreadable log shows as `native_log_unreadable`, with its own roster text. A member busy on a long turn now shows as working when the turn began before the last 1 MiB of its log (the scan reaches back up to 8 MiB). A read-only probe and runbook let the operator check first-session discovery for a member that runs as another user; that discovery isn't yet verified in production. See [Agent Teams](https://albiex.org/docs/features/agent-teams) ([#746](https://github.com/albiexai/synth-city/issues/746), [PR #964](https://github.com/albiexai/synth-city/pull/964), [#769](https://github.com/albiexai/synth-city/issues/769), [PR #966](https://github.com/albiexai/synth-city/pull/966), [#965](https://github.com/albiexai/synth-city/issues/965), [PR #1014](https://github.com/albiexai/synth-city/pull/1014)).
- **Settling an accepted revision no longer fails with an HTTP 500 when GitHub reports a check run inconsistently.** A run that GitHub gave as `in_progress` with a conclusion, or as `completed` with none, made the check observation refuse it (as intended, since reading it as green could pass a bad head), but the settlement route did not catch that and answered 500. It now answers 409 with `checks_not_observable:<reason>`, using only the observation's own fixed reason code, and leaves the attempt unchanged; the Leader settles again once the checks read consistently. Verification and the automatic-merge gate already kept such an item pending with a "checks are unavailable" note and charged no retry; tests now cover both shapes there too. The observation itself stays strict ([#1007](https://github.com/albiexai/synth-city/issues/1007)).
- **A refused summary render now says why.** `synth_city_render_github_summary` returned the same `invalid_github_summary` code for a mistyped expected body hash, an oversized body, bad or misplaced summary markers, a foreign section inside the block and bad summary text, so a body that rendered on a test call looked as if its content was refused. The code stays, and the answer now also carries a `reason` (`body_changed`, `body_invalid`, `rendered_body_too_large`, `summary_markers_ambiguous`, `summary_markers_invalid`, `summary_contains_foreign_section` or `invalid_summary_field`) with the names of the failing fields, never their values, and a matching suggestion. No guard was relaxed ([#987](https://github.com/albiexai/synth-city/issues/987)).
- **The factory status read counts shared Muse Code and Antigravity sessions like the team read does.** The factory snapshot looked for slots sharing a native session id among Codex and Claude Code slots only, while the team read also included Muse Code and Antigravity. For Antigravity the shared conversation was therefore not flagged in the factory view, where the team read reports it as unattributable; for Muse Code only the snapshot's inputs differed, because the Muse observer does not use the flag today. All three places now read one provider list ([#982](https://github.com/albiexai/synth-city/issues/982)).
- **The recorded estimate and effort limit are visible, and the Leader's extension stays under the scope ceiling.** The revision list, the work-item context (`synth_city_get_work_item_context`) and the request preflight now show the item's recorded estimate, approved limit, any extension, the scope ceiling and the room left for an extension. The extension is clamped so that the limit plus the extension never passes `max_item_effort_minutes` ([#968](https://github.com/albiexai/synth-city/issues/968)).
- **Auto-merge now runs when the last revision was superseded.** An item whose submitted revision a Leader had ended after a negative review stayed "dispatched" even after the reviewer accepted a later head, so the PR needed a hand merge. It is now verified at the accepted head and goes through the same gates as any other PR: the exact-head acceptance, green required checks, the hold label, the Leader approval and the merge policy. A reason is recorded when a gate stops it ([#972](https://github.com/albiexai/synth-city/issues/972)).
- **Harnesses pages show the agents' global scope and let you choose it.** On an install where the controller and the agents run as different users, Claude Code's global scope no longer reads the controller's own `~/.claude`. Set `harness_agent_user` to show the agent user's skills, agents, commands, hooks, MCP servers and memory. A **Global scope of** control switches users, and each page names the folder it reads and says when the controller cannot write there ([#969](https://github.com/albiexai/synth-city/issues/969)).

### Security

- **Unauthenticated team reads no longer return the dispatch nonce.** The work-item progress read and the preset work-item list now return `dispatch_nonce` as `null`. They identify the dispatch by `dispatch_generation`, a one-way public reference that no route accepts as authority. Routes that require authentication keep the nonce that operator actions need. The dispatch branch name and the publication URL still contain the nonce; that follow-up is planned for 4.3 ([#1000](https://github.com/albiexai/synth-city/issues/1000)) ([#988](https://github.com/albiexai/synth-city/issues/988), [PR #1002](https://github.com/albiexai/synth-city/pull/1002)).

## [4.1.0] - 2026-11-14

Albiex Synth City 4.1.0 makes the delivery factory steadier: owners can amend an approved plan, automatic merges require the reviewer's acceptance of the exact head, dispatch follows priority labels, and several stuck states now settle on their own.

**Not in this release (planned for 4.2):** live runtime acceptance for OpenCode 2 members, the Antigravity CLI harness, the Muse Code observation fixes, automatic dispatch-workspace provisioning, external actor token revocation, the backend CI speed-up and live Mail tool-list refresh.

### Added

- **OpenCode 2 members.** Albiex Synth City accepts OpenCode 2 or later only and refuses OpenCode 1 ([#730](https://github.com/albiexai/synth-city/issues/730), [PR #876](https://github.com/albiexai/synth-city/pull/876)). The OpenCode launch contract is reworked for OpenCode 2 ([#731](https://github.com/albiexai/synth-city/issues/731), [PR #879](https://github.com/albiexai/synth-city/pull/879)). The Install tab and the Harnesses page set up Agent Mail for OpenCode 2, and the install denies OpenCode's question tool ([#732](https://github.com/albiexai/synth-city/issues/732), [PR #884](https://github.com/albiexai/synth-city/pull/884)). See [Harnesses](https://albiex.org/docs/features/harnesses).
- **Claude Code model and reasoning effort per team member**, on every platform and not only on Amazon Bedrock ([#869](https://github.com/albiexai/synth-city/issues/869), [PR #889](https://github.com/albiexai/synth-city/pull/889)). See [Agent Teams](https://albiex.org/docs/features/agent-teams).
- **Dispatch priority labels** `priority:1` to `priority:9999` order ready issues, with the oldest issue first as the fallback ([#795](https://github.com/albiexai/synth-city/issues/795), [PR #888](https://github.com/albiexai/synth-city/pull/888)).
- **Required-check watch.** The assigned reviewer and the Leader are woken when a PR's required checks finish, and a team that has stopped moving is flagged ([#839](https://github.com/albiexai/synth-city/issues/839), [PR #878](https://github.com/albiexai/synth-city/pull/878)).
- **Healthy scope amendments and submitted-revision settlement.** An owner can amend an approved plan, and a submitted revision can be ended cleanly after review requires changes ([#859](https://github.com/albiexai/synth-city/issues/859), [PR #882](https://github.com/albiexai/synth-city/pull/882)). Approved plans carry companion paths: the tests, fixtures, docs and generated contracts that travel with the files they name ([#901](https://github.com/albiexai/synth-city/issues/901), [PR #907](https://github.com/albiexai/synth-city/pull/907)).
- **Auto-merge only after reviewer acceptance.** With the automatic merge policy a code PR merges only when the team's reviewer accepted its exact current head ([#904](https://github.com/albiexai/synth-city/issues/904), [PR #915](https://github.com/albiexai/synth-city/pull/915)). The review hold label still blocks automatic merge. See [Autonomous GitHub dispatch](https://albiex.org/docs/autonomy).
- **Isolated runtime kit** for provider live checks ([#902](https://github.com/albiexai/synth-city/issues/902), [PR #905](https://github.com/albiexai/synth-city/pull/905)). See the [isolated runtime kit guide](https://albiex.org/docs/guide/isolated-runtime-kit).

### Changed

- **Leader plan-approval wait.** A busy Leader's pending plan approval stays active for a bounded, activity-aware wait instead of escalating at once ([#843](https://github.com/albiexai/synth-city/issues/843), [PR #874](https://github.com/albiexai/synth-city/pull/874)).
- **Scope amendment rules.** Only approved amendments count toward the limit of three ([#906](https://github.com/albiexai/synth-city/issues/906), [PR #911](https://github.com/albiexai/synth-city/pull/911)). The approved plan's file list is read from `allowed_paths` or `paths` ([#908](https://github.com/albiexai/synth-city/issues/908), [PR #910](https://github.com/albiexai/synth-city/pull/910)). A healthy scope amendment is no longer refused for items with acknowledged plans or `origin/` base refs ([#890](https://github.com/albiexai/synth-city/issues/890), [PR #892](https://github.com/albiexai/synth-city/pull/892)). An active continuation on an escalated item can be settled or amended ([#887](https://github.com/albiexai/synth-city/issues/887), [PR #897](https://github.com/albiexai/synth-city/pull/897)).

### Fixed

- **Cross-user terminal lanes.** When agents run as another user and the attach fails, the lane shows one fixed message, and the message names the `!use_pty` rule when `sudo` cannot allocate its own pty ([#749](https://github.com/albiexai/synth-city/issues/749), [PR #877](https://github.com/albiexai/synth-city/pull/877)).

### Setup

- If the controller and the agents run as different operating-system users, the operator adds a command-scoped `!use_pty` rule to `sudoers` for the agent `tmux` command. Albiex Synth City does not change `sudoers`. See [Live sessions](https://albiex.org/docs/features/agent-bridge) and [Installation](https://albiex.org/docs/guide/installation).

### Evidence limits

- Several of these changes were checked with unit, component, mocked-render and hosted CI evidence. This entry makes no claim about a live check with a real OpenCode member or about OpenCode working and idle states; the Harnesses page lists those as not yet available.

## [4.0.0] - 2026-11-12

# Albiex Synth City v4.0.0 — formerly Claude Deck

**Albiex Synth City** is the new name of Claude Deck. Same project, same data, new name — now developed as `albiexai/synth-city` and documented at `albiex.org`. Old links redirect.

**Upgrading from v3.1:** stop the old version completely first, back up while stopped, then get v4.0.0 the normal source-based way (update source + dependencies, see the installation guide) and start it. Your database (`claude_registry.db` → `synth_city.db`), backups and attachments (`~/.claude-registry` → `~/.albiex-synth-city`), teams, settings and Agent Mail history move automatically on first start — no migration command, no manual renaming for a standard install. Read the [migration guide](https://github.com/albiexai/synth-city/blob/v4.0.0/docs/guide/migration-v4.md) before upgrading if you customised paths, environment variables, agent connections, or scripts.

**Breaking changes (complete list):**

- Old runtime names stop working; there are no aliases and no grace period.
- `CLAUDE_DECK_*` → `SYNTH_CITY_*` environment variables. Hand-set instance/supervisor variables must be renamed; startup warns (names only, never values) if old ones remain set.
- Agent Mail tools `deck_*` → `synth_city_*`; MCP server `claude-deck-mail` → `albiex-synth-city-mail`. Mail-setup connections the app can positively recognise are rewritten automatically (temporary failures retry on later starts; persistent failures are reported as incomplete, never as done); unrecognised or hand-written ones are left untouched, reported as needing attention, and must be re-added.
- API headers `X-Deck-*` / `X-Claude-Deck-Terminal-Token` → `X-Synth-City-*`; error codes `deck_unreachable` / `deck_http_error` → `synth_city_unreachable` / `synth_city_http_error`. Sessions must be relaunched and get fresh session credentials; the operator token is unchanged (re-enter it in the browser if the tab was closed) and authorisation checks are unchanged.
- Default database and data-folder paths renamed (above). Genuinely custom locations stay put; explicitly configured shipped defaults migrate automatically; overlapping custom locations may cause a safe stop instead of a move (see the migration guide).
- New queues/scopes default to labels `albiex-synth-city-ready` / `albiex-synth-city-design`; existing scopes keep working with their current labels.
- Release-download file names changed: `claude-deck-frontend-v…` → `albiex-synth-city-frontend-v…`; scripts that download releases must use the new names.
- Downgrade is restore-the-complete-pre-upgrade-set only (database set, data folder, provider configuration and browser state) — see the migration guide.

**Not changed:** your data model and history, backup file contents, the operator token configured on the server, and the internal identifiers that existing databases depend on. (Agent *session* credentials are the deliberate exception above: relaunched sessions register fresh ones.)

Full rename design and upgrade contract: [compatibility design](https://github.com/albiexai/synth-city/blob/v4.0.0/docs/plans/2026-11-06-rename-synth-city/compatibility.md). Report upgrade problems with your startup log — never post tokens or credentials.

## [3.1.0] - 2026-10-14

v3.1 makes the factory pages readable for a Director, and hardens the local API.

### Upgrade notes
- **Node.js 22.12 or later** is now required to build and test the frontend. Vite 8 and Vitest 5 need it. `scripts/install.sh` checks the version.
- **Agent Mail authentication is strict by default.** Agents need their Mail session credential, and external actors read and write only threads they created or are addressed in. When a Director key is configured, Agent Mail setup, member edits, actor creation and the UI's Mail reads need it. An install with no Director key keeps working as before and shows a recommendation to set one. An explicit opt-out restores the earlier unauthenticated reads; writes always need a key. See the Agent Mail guide.
- **Controller upgrades:** the maintenance upgrade now tolerates nullable columns that a startup migration adds, and accepts checkpoints from owners that work in a leased dispatch workspace. Its CLI prints the refusal reason code.

### Added
- **Overview:** answers what has happened, what is happening and what still needs to happen. It shows a campaign progress bar, a team summary card, the supervisor's status, unanswered release reminders, and items that wait for someone.
- **Teams:** a readable team page (header and members first, editing behind Edit team), a link from a team to its parent issue, and From Bridge and From Mail creation from the selected sessions only.
- **Audit:** a plain-language delivery summary, a readable activity feed, a "Needs a look" panel for refused agent requests, and Team, Repository and Window selects. Events unlock only when the Director chooses to.
- **Agent Mail:** "Waiting on someone" first, conversations grouped by team, a compact roster, the sender shown as Deck, Director or agent, and Mail setup on each harness page.
- **Live sessions:** a readable session list with Kill away from Watch, Team lanes that show every member four at a time, and the shared Director-key prompt for new sessions.
- **Harnesses:** breadcrumbs, a page per harness with grouped native pages, a compact list, and local projects folded into harness pages.
- **Factory signals:** one shared agent status across Agent Mail, Live sessions and Teams; an attention signal when required CI cannot be read; an optional supervisor check-in; unattended-launch results.
- **E2E journeys:** an isolated Playwright instance with deterministic seed data, and a required `e2e` CI job. Every lane has active journeys, including contrast, keyboard and a no-flicker check of the factory pages.

### Changed
- **Work and Repositories** are the single home of a work item and of repository setup. The Work list is compact and defaults to active work. Repository setup no longer asks for the key on entry or requires hand-typed paths.
- **Plain-language copy** on Director-facing pages: for example "Teams", "Director" and "updated" times.
- **Frontend dependencies:** Tailwind CSS 4, Vite 8 with plugin-react 6, lucide-react 1.x and Vitest 5.

### Fixed
- **Flicker:** the factory pages no longer show a "Refreshing…" line or flash "Previous" labels during each background refresh.
- **Delivery:** a pending check no longer uses up the merge retry budget; draft PRs are never promoted or auto-merged, and a configured review-hold label is honoured; a status report cannot move a merged item back to escalated.
- **Dispatch:** the Leader acknowledgement deadline starts when the plan request arrives; native owner contact renews in a leased dispatch workspace; workspace-release reminders are bounded; a merged item keeps no active continuation revision.
- **Factory pages** stop polling after a permanent 404 or 422, show local times in the right time zone, show a way back and plain errors on the Work item page, and keep the reader's place on Audit.
- **Accessibility:** WCAG AA contrast fixes in both themes (team cards, Autonomy, Agent Mail badges, Live sessions counts, Team lanes labels).

### Security
- **Local API hardening:** settings writes need the Director key when one is configured; Agent Mail authentication defaults as described in the upgrade notes; the Agent Mail install routes need the Director key.
- **Unattended team sessions:** interactive question prompts are blocked, and workspaces are pre-trusted for team sessions.


## [3.0.0] - 2026-10-09

### Added
- **Overview, Work and Repositories**: Show factory work counts, owners, waiting reasons, pull request context, and watched-scope intake, polling and overlap observations across teams.
- **Harnesses**: Show the versioned operations and readiness catalog for Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI and Pi, with guarded native pages. The catalog does not create an editor or grant authority.
- **Guided repository configuration**: `/repositories/new` keeps the draft, the saved configuration, the reviewed launch and the activation as separate steps.
- **Explicit Leader authority**: Teams sets the Leader through the team's `leader_slot_id`.
- **Audit history and metrics**: The factory audit ledger and delivery metrics record observed actions and outcomes. See `docs/guide/factory-audit-and-metrics.md`.
- **Agent Bridge**: Codex CLI sessions can launch on Amazon Bedrock with a provider-aware platform selector, a per-session `model_provider = "amazon-bedrock"` override, and optional AWS region, profile and model fields.
- **Version sync**: `scripts/bump-version.sh` also syncs `frontend/package-lock.json`, `backend/uv.lock` and the backend `app_version`.

### Changed
- **Product positioning**: Claude Deck is a self-hosted workspace to observe and intervene in bounded coding-agent attempts on GitHub issues, with mixed harnesses, visible policies and recovery controls. Native configuration and manual sessions stay available without automatic dispatch.
- **Version**: The runtime version response and the application package metadata report 3.0.0.
- **CI**: Product CI also runs for pull requests and pushes on `release/v3.0.0`.
- **Upgrade**: Existing databases upgrade in place. Back up `backend/claude_registry.db` first. Downgrade restores that backup. See `docs/guide/installation.md`.

### Fixed
- **Agent Teams**: Unsafe multi-slot Codex `resume --last` launches in the same repository are blocked. Codex hook session keys stay distinct per team slot.
- **Agent Mail**: Compose labels offline and not-wakeable recipients clearly before storing mail for later delivery.

### Evidence limits
- Finished is a tracking state. It is not independently reviewed delivery, reliability, cost or time saved.
- Cost is unknown. This release makes no performance, cost or time-saving claim.
- Native adapters stay provider-specific. Catalog support does not mean equal native capability across harnesses.
- The manual Bridge trial (V14) is not performed. Pilot participants, comparisons and human benefit measurements are not available.

## [2.0.1] - 2026-06-20

### Added
- **Claude Code Config**: Added coverage for current Claude Code settings such as advisor model, fallback model chains, Remote Control startup, push notifications, notification channel, theme, auto-compact, file checkpointing, and newer safety/privacy toggles.
- **Config editor helpers**: Added validated JSON editing for complex settings objects/arrays and a boolean map editor for plugin enablement.

### Changed
- **Dashboard**: Dashboard cards and navigation are now provider-aware so Codex selection does not show inaccessible Claude Code-only cards as if they were Codex pages.
- **Codex provider pages**: Codex MCP servers, plugins, feature flags, and configuration inventory now route to provider-appropriate pages instead of dead-end dashboard stats.
- **Claude Code settings**: Plugin marketplace settings, worktree symlink directories, sandbox Mach lookup settings, and managed marketplace policy values now use the JSON shapes documented by Claude Code.
- **Docs**: Refreshed release, Config, and Dashboard docs to describe the 2.0.1 stabilization fixes.

### Fixed
- **Usage costs**: Claude Code usage dashboards now calculate costs for current Claude model aliases such as Sonnet 5, Fable 5, Opus 4.6/4.7/4.8, Sonnet 4.6, and Haiku 4.5 instead of showing `$0.00` with non-zero token usage.
- **Usage cache**: Usage cache keys now include the pricing table version, avoiding stale zero-cost aggregates after pricing support changes.
- **Config defaults**: Corrected stale UI defaults/descriptions for auto-updates, sandbox auto-allow, thinking summaries, plan auto-mode, and turn duration.

## [2.0.0] - 2026-06-19

### Added
- **Agent Mail**: Durable local mailbox coordination for Claude Code and Codex CLI agents
  - Per-repository and Agent Team slot participants with role and charter metadata
  - Structured direct messages, context requests, handoffs, replies, read state, acknowledgements, and inbox load
  - Agent-facing MCP tools for team discovery, inbox checks, replies, context requests, and handoffs
  - One-click install and uninstall flows for Claude Code and Codex MCP/hooks configuration with best-effort backups
  - Best-effort tmux wake nudges for visible sessions through Agent Bridge
- **Agent Teams**: Saved rosters for launching or reusing local agent sessions
  - Manual team creation, team creation from Agent Mail participants, and team creation from visible Agent Bridge sessions
  - Team slots with provider, repository, display name, role, charter, bootstrap prompt, launch mode, provider options, and enabled state
  - Launch planning that checks provider availability, Agent Mail readiness, reusable tmux sessions, disabled slots, and launch option validity
  - Same-repository planner/reviewer and implementer workflows through distinct Agent Mail team-slot identities
- **External local orchestration**: Token-bound same-machine Agent Mail API for tools such as OpenClaw
  - External actor registration, member discovery, direct messages, broadcasts, context requests, handoffs, replies, request status, bounded waits, and acknowledgements
  - Agent Teams launch endpoints usable by local external automation after plan review
- **Agent Bridge session creation**: Searchable project picker and Codex model/profile selectors with custom-value fallback.

### Changed
- **Multi-agent workflow**: Agent Bridge, Agent Mail, and Agent Teams are now the supported surfaces for local session visibility, communication, and reusable rosters.
- **Agent Mail dashboard**: Connected, observed-only, not wakeable, and inbox-load states now describe delivery behavior more explicitly.
- **Agent Mail docs**: Setup documentation now explains required MCP/hooks configuration and the current tmux-only wake path.
- **Dependencies**: Merged low-risk package updates including React package alignment and small UI/runtime dependency updates.

### Removed
- **Presence**: Removed the Presence frontend route, backend route/service, hook integration, tests, and navigation. Existing inert SQLite tables may remain in local databases, but no active backend polling or UI surface uses them.

### Fixed
- **Agent Mail install feedback**: Install and uninstall actions now refresh status and show clearer results for Claude Code and Codex configuration.
- **Agent Mail roster accuracy**: Dashboard member counts now distinguish durable members from observed sessions and collapse bridge-observed/MCP sessions under the same member where appropriate.
- **Agent Mail hook output**: Claude Code and Codex hooks return provider-valid JSON so hook failures are not shown for normal mailbox checks.
- **Agent Bridge startup flow**: The development script now avoids transient frontend proxy noise by coordinating backend/frontend startup more carefully.

### Security
- **External Agent Mail boundary**: External actor creation is loopback-only, external endpoints require bearer tokens, and per-actor rate limits protect the local orchestration surface within Claude Deck's existing local trust model.

## [1.3.1] - 2026-06-11

### Fixed
- **Frontend runtime alignment**: Aligned `react` and `react-is` with the installed React DOM version to avoid production render failures from mixed React package versions.

### Changed
- **Documentation screenshots**: Refreshed README screenshots, including the Agent Bridge mixed-provider view, dashboard, config, and MCP visuals used for the release.

## [1.3.0] - 2026-06-08

### Added
- **Codex CLI support**: Provider-aware Codex support is now stable enough for everyday use
  - Agent Bridge discovers mixed Claude Code and Codex tmux sessions
  - Codex sessions can be spawned, resumed, forked, attached to, and killed from the UI
  - Provider switcher keeps Claude Code and Codex surfaces separate instead of showing unsupported pages
- **Codex Config**: Safe TOML editor for Codex settings
  - Structured General and Runtime cards for model, profile, reasoning effort, sandbox mode, approval policy, search, strict config, and alternate screen behavior
  - Dropdowns for known Codex enum values while keeping open-ended fields editable
  - Help tooltips for documented settings and feature flags
  - Feature flag inventory from `codex features list`, including editable overrides for flags such as goals, memories, hooks, multi-agent, shell tool, and network proxy
  - Profile diagnostics for active/default profile resolution, profile files, overrides, missing references, and malformed profiles
- **Codex MCP and Plugins**: Provider inventory and safe CLI-backed mutations
  - MCP inventory from `codex mcp list --json`
  - MCP add/remove through the Codex CLI with validation
  - Plugin inventory from `codex plugin list`
  - Plugin install/remove where the installed Codex CLI exposes safe commands
- **Codex Backup Export**: Redacted export-only backups for Codex config, profile files, rules, and provider inventory metadata
- **Projects**: Project discovery is easier, with directory browsing support when adding project paths

### Changed
- **Provider model**: Provider status, capabilities, diagnostics, and normalized errors now drive the UI for Claude Code and Codex CLI.
- **Documentation**: README and VitePress docs now describe the stable Codex support surface, the remaining provider boundaries, and the release-ready dependency updates.
- **Frontend toolchain**: Updated TypeScript to 6.0.3, `@vitejs/plugin-react` to 5.1.4, ESLint tooling, React DOM, PostCSS, Tailwind Merge, and Node types.

### Security
- **Codex privacy boundary**: Codex auth, history, model cache, SQLite state, prompt text, and raw cache payloads remain excluded from raw viewers and backups.
- **Codex restore policy**: Automatic Codex restore is refused because exports intentionally omit provider-owned local state.

## [1.2.0] - 2026-04-22

### Added
- **Presence Dashboard**: Real-time multi-session monitoring via Claude Code HTTP hooks with user prompt previews, file type coloring, and status accuracy improvements
- **Header System Status**: Live system status indicators in the application header
- **Settings Editor Updates**: Additional Claude Code settings cards, split settings modules, hook editor improvements, and structured `fileSuggestion` object editor (command + timeout)
- **Usage Export**: Export daily, session, monthly, billing-block, and summary usage data to JSON or CSV
- **Context Window Analysis**: Tool usage patterns table and 1M context window / category alignment with Claude Code `/context`
- **CC Bridge**: Suggest configured projects in the New Session directory field
- **Dev Server**: `--host` flag in `scripts/dev.sh` for binding to non-loopback interfaces

### Fixed
- **Presence & Sessions**: Performance bottleneck fixes for session listing and presence status updates, plus filtering generic notifications and avoiding reactivation of stopped sessions
- **CC Bridge**: Allow terminal WebSockets from non-loopback origins and prevent Resume mode from overflowing the New Session dialog
- **Context Window**: Fix Skills and Custom Agents category over-counting compared to Claude Code `/context`
- **Dev Server & Config**: Clean up descendant processes on Ctrl-C in `scripts/dev.sh`, guard array editors against non-array values, and resolve crashes in MCP servers, dashboard, CC Bridge, and hook parsing

## [1.1.0] - 2026-03-03

### Added
- **CC Bridge**: Live terminal bridge to Claude Code sessions running in tmux
  - Multi-terminal grid layout supporting up to 4 simultaneous panes (auto-layout: 1, 2-column, or 2x2 grid)
  - Per-pane read-only/interactive mode toggle, fullscreen, attach/detach, and close controls
  - Active terminal focus indicator — green glow on the focused pane
  - Session discovery via `tmux list-panes` with auto-refresh polling
  - Spawn new Claude Code sessions (plain, worktree, or resume mode) from the UI
  - Kill sessions with optional worktree cleanup
  - WebSocket-based PTY relay with xterm.js (WebGL rendering, web links)
- **Projects**: Discover projects from `~/.claude/projects/` session history
- **Dashboard**: Cache stats in context to avoid re-fetching on navigation
- **Documentation**: VitePress documentation site with guide, features, and API reference

### Fixed
- **CC Bridge**: Prevent orphaned `tmux attach-session` processes from accumulating on server reload/crash via `PR_SET_PDEATHSIG` and startup cleanup
- **CC Bridge**: Fix terminal not rendering in React StrictMode due to race condition in async attach flow

## [1.0.0] - 2026-01-22

### Added
- Initial release of Claude Deck
- **Dashboard**: Overview of Claude Code configuration status and usage statistics
- **MCP Server Management**: Add, edit, remove, and configure MCP servers (global and project-scoped)
- **Commands Management**: Create and manage custom slash commands with argument support
- **Plugins Management**: Install, configure, and manage Claude Code plugins
- **Hooks Management**: Configure pre/post hooks for various Claude Code events
- **Permissions Management**: Manage allowed and denied permissions for tools
- **Backup & Restore**: Full backup and restore functionality for all configurations
- **Project Management**: Support for project-specific configurations
- **CLI Executor**: Execute Claude CLI commands from the web interface
- **Usage Tracking**: Track and visualize API usage and costs

### Technical
- FastAPI backend with async SQLAlchemy and SQLite
- React 18 frontend with TypeScript, Vite, and shadcn/ui
- RESTful API at `/api/v1/`
- CORS configured for local development

[Unreleased]: https://github.com/albiexai/synth-city/compare/v4.6.0...HEAD
[4.6.0]: https://github.com/albiexai/synth-city/compare/v4.5.0...v4.6.0
[4.5.0]: https://github.com/albiexai/synth-city/compare/v4.4.4...v4.5.0
[4.4.4]: https://github.com/albiexai/synth-city/compare/v4.4.3...v4.4.4
[4.4.3]: https://github.com/albiexai/synth-city/compare/v4.4.2...v4.4.3
[4.4.2]: https://github.com/albiexai/synth-city/compare/v4.4.1...v4.4.2
[4.4.1]: https://github.com/albiexai/synth-city/compare/v4.4.0...v4.4.1
[4.4.0]: https://github.com/albiexai/synth-city/compare/v4.3.0...v4.4.0
[4.3.0]: https://github.com/albiexai/synth-city/compare/v4.2.0...v4.3.0
[4.2.0]: https://github.com/albiexai/synth-city/compare/v4.1.0...v4.2.0
[4.1.0]: https://github.com/albiexai/synth-city/compare/v4.0.0...v4.1.0
[4.0.0]: https://github.com/albiexai/synth-city/compare/v3.1.0...v4.0.0
[3.1.0]: https://github.com/albiexai/synth-city/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/albiexai/synth-city/compare/v2.0.1...v3.0.0
[2.0.1]: https://github.com/albiexai/synth-city/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/albiexai/synth-city/compare/v1.3.1...v2.0.0
[1.3.1]: https://github.com/albiexai/synth-city/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/albiexai/synth-city/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/albiexai/synth-city/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/albiexai/synth-city/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/albiexai/synth-city/releases/tag/v1.0.0
