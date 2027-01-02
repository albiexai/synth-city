# Supervisor guide

This guide tells a [Supervisor](/guide/glossary) how to run a Synth City campaign. The Supervisor can be a person or an agent. In this guide, "Supervisor" means an external or a managed Supervisor. Use it with the [Supervised Factory Playbook](/guide/supervised-factory-playbook), which describes the whole process. This guide covers the daily work: the check-in, the merge audit, splitting an issue, upgrades and recovery. You can run a check-in and a merge audit from this guide alone.

The supported scripts are in `scripts/supervisor/` in the Synth City source checkout. They use existing product routes and the GitHub CLI. They add no product route.

The [Supervisor report runner (not enabled)](https://github.com/albiexai/synth-city/blob/master/docs/deploy/managed-supervisor-runner.md) is separate infrastructure. It is not a managed Supervisor, and it provides no recovery authority.

## What a Supervisor decides

| Decision | Who decides |
|---|---|
| Roster, models, budget, publication and releases | The Director |
| Admission, routing, gates, splits and recorded recoveries | The Supervisor |
| Plans, assignment and sequencing inside a team | The team's Leader |
| Acceptance of an exact head | An independent verifier |

A Supervisor works within its recorded delegation. If an action is not delegated, ask the Director first.

## Where you see a Supervisor

The team page shows the state of the team's Supervisor in its header. A Director changes the assignment there.

The Supervisor page shows your managed Supervisor, with its terminal and chat. It also lists, for every team, an external Supervisor and a default Supervisor: its name, the team, its last check-in and the same state as the team page. An external Supervisor runs outside the factory, so that page has no terminal, no chat, and no start or stop for it.

The launch form on the Supervisor page shows a team that has another Supervisor as taken. You cannot choose it.

## The charter of a Supervisor that the factory starts

The factory gives each Supervisor that it starts a charter: how it talks to its owner by chat, which actions need the owner's confirmation, and what its permission mode cannot do. The charter is an option of the launch command, so other processes on the factory's computer can read it. It holds no secret. An external Supervisor does not get it.

Chat needs both the tools and the charter. The session answer of the API has `chat_ready`, which is true when the session was started with the current chat rules.

| Start | Tools | Charter and chat |
|---|---|---|
| Fresh start | The current tools | The current charter. The Supervisor can have chat. |
| Resume of a conversation | The current tools | The conversation keeps the charter that it was started with, in Claude Code and in Codex. So a conversation from before v4.7 has no charter and gets no chat. |
| A Supervisor that keeps running through an upgrade | The tools from its start | The charter from its start. |

So after an upgrade, start a Supervisor fresh when it needs new tools and chat. Until then the Supervisor page and the chat say so. A conversation from before v4.7 that you open again inside the harness may not know the chat rules.

The owner's side is described in [Chat with your Supervisor](/features/supervisor-chat) and [Connect Slack](/guide/connect-slack).

**Files in the chat.** The owner can send PDF and text files. Send only files whose origin you know: the factory does not check a file for harmful content. For a Supervisor on Codex, we recommend the package `poppler-utils` on the factory's computer. Its `pdftotext` reads the text of a PDF. It is not required.

### Reserved actions

Before one of these actions, the Supervisor sends its owner a `confirmation_request`, waits for the "yes", and claims it with `synth_city_claim_confirmation`. The "yes" counts once, for that action on that target. After a restart of the controller, a "yes" that was not claimed no longer counts, and the Supervisor must ask again. Until the owner writes, the Supervisor sends nothing else to the chat: any other message from it cancels the request.

1. Publish, tag or delete a release, or announce one.
2. Merge into the default branch, or change its protection. Merges that the team's policy makes in a release branch are not reserved.
3. Merge by the recovery path on a team that merges by hand. The factory refuses this to a Supervisor; the owner does it.
4. Change the roster, a model, a budget or an effort limit, a merge policy or a campaign's scope.
5. Start, finish or cancel a campaign.
6. Upgrade, restart, back up or restore the factory, or change its settings.
7. Create, change or show a credential, a user, a Director or a link.
8. Close an issue or a pull request as not wanted, delete a branch with unmerged work, or rewrite shared history.
9. Send anything to people outside the factory, in the owner's or the project's name.
10. Spend money.

Items 4 to 7 are for a Director or an admin. A "yes" does not let a Supervisor use their routes: it does the part that it may do, or hands the step to its owner. A confirmation never replaces a check of the factory. The list is a rule for the Supervisor, not a barrier: the factory cannot stop it from using GitHub directly.

## Propose a setup for another repository

In Quick start mode, a managed Supervisor can propose a new repository, team and repository scope. The Supervisor already serves a team of its owner. The proposal uses the same setup service as [`synth-city setup`](/guide/quick-start#set-up-from-the-factory-terminal).

### Send the proposal

Use the exact factory script command in the Supervisor's charter. Run it from the managed Supervisor's own pane. The script uses the current pane identity. Its permission mode still applies. An external Supervisor cannot use this action.

Save a JSON request as `setup-proposal.json` in the Supervisor's checkout. Use the names of the repository and the team the owner wants.

The following example includes all seven fields. `Example/Project` is a sample repository.

```json
{
  "repo_owner": "Example",
  "repo_name": "Project",
  "base_ref": "origin/HEAD",
  "repo_path": null,
  "team_name": null,
  "harness": "codex-cli",
  "builders": 2
}
```

| Field | Value |
|---|---|
| `repo_owner` | Required GitHub owner name. |
| `repo_name` | Required GitHub repository name. |
| `base_ref` | `origin/HEAD` by default, or a branch such as `origin/main`. |
| `repo_path` | `null` for the factory's setup folder, or an existing primary checkout in the factory account's home. |
| `team_name` | `null` to use the repository name, or a team name. |
| `harness` | Required. `claude-code` or `codex-cli` for the team members. |
| `builders` | Integer from 1 to 4, default 2. |

Use printable, single-line names and paths. The factory refuses unknown fields and invalid values. The roster has one Leader, the selected number of Builders, and one Reviewer. The request has no fields for charters, area labels, models, effort or launch options.

Append these arguments to the exact script command in the charter (`supervisor_api.py` with its installed Python path).

```text
POST /api/v1/factory/setup-proposals --json setup-proposal.json
```

Use the path of the request file if it is different. The script reads the JSON file and sends the request to the controller. Use only the Supervisor's pane identity. Do not supply a user session, the emergency key or any other credential.

If submission succeeds, the answer contains `proposal_id` and `"status": "open"`. Give the owner that ID. Tell the owner where to review it.

The factory checks the request form and the proposing Supervisor's authority. It does not resolve repository facts or start setup during submission. If the script refuses the proposal, tell the owner what it reported. In Dedicated mode, tell the owner to use **Add a repository** in the web app.

### Review and decide

1. The original owner signs in as an admin. Open **Supervisor → Setup proposals** in the web app. Open the proposal for the requested repository.
2. Read the full resolved plan and preflight checks. The plan includes the repository, checkout, labels, members, harness, settings, computer changes and what stays off.
3. Compare the proposal ID and full plan hash. Select **Approve**, then **Confirm approval** for the displayed plan. To refuse the proposal, select **Decline** instead. A blocked or unknown check prevents approval.
4. Read setup progress. When setup completes, follow the link to **Teams**. Review the separate member launch plan before starting agents.

The v4.7.1 design also provides proposal review in the `synth` terminal client. Use that review when it is available in your client. Leave an attached terminal to reach the Supervisor screen. The same owner and exact-plan confirmation rules apply.

A chat answer never approves setup. The Supervisor submits only a proposal. The owner decides in the review interface. The factory checks the owner, active admin session, proposing Supervisor and team binding again at approval. It checks the full plan hash before any setup effect. The reserved-action list and its chat confirmation rules remain in force.

### If the proposal or result changes

- A proposal lasts 30 minutes. A newer proposal from the same Supervisor replaces its open proposal. A controller restart loses proposals.
- If submission returns an unclear answer, ask the owner to check the proposal list before submitting another request.
- If a plan changes or the proposal expires, review a current preview. If a check blocks setup, correct the cause before a new approval.
- If approval or decline returns an unclear answer, read the result by the original proposal ID. Do not repeat the decision. A missing proposal alone does not establish whether approval succeeded.
- If setup stops, review its recorded state before confirming a new preview. The factory does not continue setup by itself.

Setup binds the new team to the proposing Supervisor. The Supervisor's first team and checkout stay in use. The new team autonomy and repository scope switches both stay off. Launching the members and enabling automatic work are separate owner actions.

## Permission limits

You choose the permission mode when you start a Supervisor. An admin lists the allowed modes in [`SUPERVISOR_PERMISSION_MODES`](/reference/environment-variables); the first one is the default. The default list is `unattended,ask`.

| | Work without asking, Claude Code | Work without asking, Codex CLI | Ask in the terminal | Full access |
|---|---|---|---|---|
| Mail and chat | yes | yes | yes, may ask | yes |
| GitHub through `gh` | issues, pull requests, runs, releases; not `gh api` | yes | asks | yes |
| Commit, tag, push | yes | no commit, no `git add` and no new branch; hands code to a builder | asks | yes |
| The factory's script | yes | yes | asks | yes |
| Files | edits its checkout; reads what the agents' user can read | the same | reads without a question (Claude Code: in its checkout); asks before an edit | everything the agents' user can |
| Network | only through allowed commands | open | asks | open |
| Other commands | read-only commands (`whoami`, for example) run; the rest is refused, without a question | run inside Codex's sandbox | read-only commands run; asks before the rest | yes |
| Your own settings, plugins, skills, other MCP servers | not loaded; the organisation's managed settings still are | loaded; your command rules (`.rules`) and MCP servers can go beyond the sandbox | loaded | loaded |
| Is it a security barrier? | **no**: an allowed `git` or `gh` command can start other programs | for shell commands, with the exceptions above | no, you decide each time | no |
| For more | choose "Ask in the terminal" | choose "Ask in the terminal" | an admin lists `full_access` | — |

In **Ask in the terminal**, the factory starts the harness so that it asks you, also when the harness or a settings file would choose another mode. What your own settings already allow still runs without a question. Codex CLI starts with a sandbox that can only read. It asks you, and not its automatic reviewer, before each edit, each `git` command that writes, and each command that needs the network.

The factory sets the sandbox of Codex CLI in **Ask in the terminal** and in **Work without asking**. In both, your command rules (`.rules`) and the managed requirements of your organisation still apply. A named permission profile of your own does not apply, and neither do the files that it denies: Codex can read them without a question.

In this mode, each chat answer needs a permission in the terminal, unless your own settings already allow it. Chat messages wait while the Supervisor is at a prompt, so you must open the terminal to answer. The chat [tells you](/features/supervisor-chat#how-it-works) when the Supervisor has your message and waits at a prompt.

With **Claude Code** in **Work without asking**, a sign-in or model provider that is set up only in your own `settings.json` does not work. Set it in the factory's platform options, or use **Ask in the terminal**.

With **Codex CLI** in **Work without asking**:

- Codex can also write in the temporary folders (`/tmp`, `$TMPDIR`). It refuses `git commit`, `git add` and `git switch -c`, because the repository's `.git` folder is read-only there.
- The launch is refused when your Codex settings, or the repository's, change the factory's Mail server.
- Codex must trust the Supervisor's checkout. A factory with the [trust helper](/reference/environment-variables) does this itself. Without it, the first launch is refused with `The factory could not confirm its Mail server in Codex`. Start the Supervisor once in **Ask in the terminal**, accept the trust question in its terminal, stop it, and start it again.

## Safety rules

Follow these rules in every step of this guide.

- **No pattern kills.** Never use `pkill`, `killall`, `pgrep -f` or `ps | grep` to choose a process. Stop only a PID that you started and recorded. Never signal the tmux server or an agent pane.
- **Do not stop a native owner session for an upgrade or a restart.** The supported upgrade preserves native sessions. Restarting a waiting owner can also invalidate the process lifetime that operator recovery needs. Read the wait reason first. Stop a session only when you have identified that exact session and hold specific authority for it. After any restart, run the [check and resume list](/guide/supervised-factory-playbook#check-and-resume) of the playbook before you enable anything again.
- **Never print a token or a dispatch nonce.** Never write one to a file, a log, a commit or a GitHub text. Keep dispatch nonces off GitHub.
- **Read the database read-only.** Never edit a row to get past a guard.
- **Give an unattended member no interactive question tool.** Give every charter a Supervisor address and the escalation order: Leader, then Supervisor, then Director.
- **Do not merge by hand** except in the recovery merge below.

## The three secrets

| Secret | How a script reads it |
|---|---|
| Operator token (the emergency key) | Only from a hidden prompt, when a person gives `--prompt-operator-token`. A terminal that cannot hide the input is an error. A Supervisor never uses this token, and no script sends `SYNTH_CITY_OPERATOR_TOKEN` from the environment. |
| Supervisor token | From a file that you name with `--supervisor-token-file`. The file must be a regular file, owned by you, with mode 600. A link is refused. |
| GitHub access | From the `gh` CLI login of the user who runs the script. The scripts never read or print it. |

A script sends the operator token only in the header `x-synth-city-operator-token`, and the supervisor token only as `Authorization: Bearer ...`. Plain `http` is allowed only to `localhost` or a loopback address. Use `https` for any other address. A URL with a user name or a password is refused. Every answer is cleaned of the token values before the script prints anything.

## Run a check-in

Run a check-in every 15 to 30 minutes during a campaign.

```sh
# An external Supervisor
python3 -B scripts/supervisor/checkin.py --preset PRESET_ID \
  --supervisor-token-file /path/to/supervisor-token
# A managed Supervisor, in its own pane
python3 -B scripts/supervisor/checkin.py --preset PRESET_ID --base-url http://127.0.0.1:PORT
```

The script uses the authority that the Supervisor already has, on its own team. A managed Supervisor needs no token: its pane holds the session id `SYNTH_CITY_SUPERVISOR_SESSION_ID`, and the controller checks the pane itself. Give the base URL with the address `127.0.0.1`: the controller refuses `localhost` from a pane. When you also give a token file, the script uses only the file.

| Option | Meaning |
|---|---|
| `--preset` | The team preset id. Required. |
| `--base-url` | The product address. The default is `http://127.0.0.1:8000`. |
| `--supervisor-token-file` | The token file of an external Supervisor, for the summary and the inbox. Without it, and outside a managed Supervisor's pane, the inbox step is skipped. |
| `--prompt-operator-token` | For a person: ask for the operator token with hidden input. Every step but the inbox then uses it. |
| `--since-id` | Show inbox messages above this id. Start at 0. Use the id from the last run only when that run printed `highest inbox id:` (see [Keep the inbox cursor](#keep-the-inbox-cursor)). |
| `--idle-minutes` | Report a member that is idle longer than this. The default is 20. |

The script sends only GET requests and writes no file. The product's activity and summary reads can record native observations on the server, as they do for the web page.

### The steps

Each step prints one line that starts with `ok`, `attention`, `error` or `not available`. One failed step does not stop the others. An answer that lacks a field that the step needs is an `error`, never an `ok`.

A Supervisor cannot read every step:

| Step | External Supervisor | Managed Supervisor |
|---|---|---|
| `health` | Only whether the controller is running (`GET /health`) | The same |
| `summary`, `inbox` | Yes | Yes |
| `activity` | `not available` | Yes |
| `overview` | `not available`; the summary lists what needs attention in the team | The same |

`not available: STEP` is not an error and does not change the exit code. Without any authority the `summary` step is an error, so a check-in that saw nothing never passes. Another team's summary is an error too.

| Step | Route | Attention means |
|---|---|---|
| `health` | `GET /api/v1/health` | Status or health is not `ok`, or the open findings are unknown. |
| `summary` | `GET /api/v1/agent-teams/presets/PRESET/summary` | A hold, an attention item, a human action, unreadable required CI, incomplete coverage, or a late or absent Supervisor check-in. |
| `activity` | `GET /api/v1/agent-teams/presets/PRESET/activity` | A member that is stopped, waiting for input, or idle longer than `--idle-minutes`. |
| `overview` | `GET /api/v1/factory/overview?team_id=PRESET` | Work items that need attention. |
| `inbox` | `GET /api/v1/external/agent-mail/supervisor-inbox` | New messages for the Supervisor. The script reads the newest 50. |

The exit code is `0` when every step is ok, `1` when a step needs attention, and `2` when a step or the setup failed.

### Keep the inbox cursor

The `inbox` step ends with one of two lines.

- `highest inbox id: N` means that the read was complete. Save N and use it as `--since-id` in the next run.
- `highest inbox id seen: N (not a confirmed cursor)` means that the newest page was full and every message in it was above your saved id. Older messages above your saved id may be missing. Keep your saved id. Do not use N. Read the older decisions first: call the route with a larger `limit` (the route allows up to 100) from a client that keeps the token out of the command line, or read them in the Agent Mail page. If a gap is still not covered, report incomplete coverage to the Director.

An unseen decision is worse than a message that is shown twice, so never advance the saved id past a gap.

### What to do with a finding

| Finding | Action |
|---|---|
| `coverage incomplete` | Read again. Do not act on an incomplete read. |
| A hold | Read the hold code. Only the operator clears a security hold. Do not retry or clear it. |
| `human action, act now` | Tell the Director. The request has a current assessment. |
| `human action, stale` | Ask the Leader to refresh the assessment. |
| `required CI unreadable` | Check GitHub access and the configured workflows. This consumes no retry budget. |
| A member idle or waiting for input | Read that member's Mail and pane. An unanswered decision is the usual cause. Answer it. Do not restart a waiting member unless you have identified that session and hold specific authority (see the safety rules). |
| New inbox messages | Answer with the Supervisor's own identity (see [Answer as the Supervisor](#answer-as-the-supervisor)). |
| `supervisor check-in late` | Record the next check after a successful run (see [Answer as the Supervisor](#answer-as-the-supervisor)). |

### Answer as the Supervisor

The Supervisor is a bound external Mail actor. It is not a team member, so the member tool `synth_city_send_message` does not send as the Supervisor. Use the actor's token as `Authorization: Bearer ...` on these routes. The helper's `--supervisor-token-file` applies to the helper process only. It does not authenticate any other call.

| Action | Route and body |
|---|---|
| List members, to find a recipient | `GET /api/v1/external/agent-mail/members` |
| Answer by direct message | `POST /api/v1/external/agent-mail/messages` with `recipient_member_id`, `subject` and `body_markdown` |
| Promise the next check | `POST /api/v1/external/agent-mail/supervisor-checkin` with `preset_id`, `next_check_at` (an ISO 8601 UTC time within 24 hours) and `note` |

An agent Supervisor can promise the next check with the MCP tool `synth_city_supervisor_checkin(preset_id, next_check_at, note)`. The tool reads the actor's token from the environment variable `SYNTH_CITY_EXTERNAL_ACTOR_TOKEN` and accepts no token argument. Only the bound actor can use it. Make the call after each successful check-in. A check-in grants no approval, retry, lease or merge authority.

### What the script does not read

Do these by hand at each check-in.

- **Panes.** Read the last six lines of each member's pane through the agent tmux wrapper. Look for `error`, a trust prompt, "hooks need", a login prompt, a usage or rate limit, "press enter", `(y/n)` and "approve". A prompt that nobody answers stalls the member.
- **Usage limits.** Tell the Director when a Claude or Codex account has about 15% left. Read the Codex weekly percentage from the newest rollout file of the agent user.
- **GitHub quota.** Run `gh api rate_limit` as the agent user, because the factory and the agents share it. Slow down admissions when `core` is low.
- **Open PRs.** Run `gh pr list --base BASE --state open`. Check the draft state, the hold label and the head.

## Run a merge audit

Run a merge audit after every merge and at each check-in. The rule is: every PR merged into the base has an `accepted` verdict from a current independent verifier for its exact merged head.

```sh
python3 -B scripts/supervisor/audit_merges.py --db PATH_TO_SQLITE --scope-id SCOPE_ID
```

| Option | Meaning |
|---|---|
| `--db` | The SQLite evidence file. The script opens it read-only. Use the installation's database or a copy. |
| `--scope-id` | The GitHub scope id in that file. |
| `--restore-hold` | Opt in: add the configured review hold to an eligible open PR. Without it the script changes nothing on GitHub. |

The script lists the pull requests of the scope's base branch with GitHub GET requests. For each merged PR, and each open PR that is not a draft, it asks the evidence file the same four things as the product's merge gate. Never use the verdict table alone: it can hold an obsolete verdict.

1. The verdict is the latest active head review for this attempt, this PR and this exact head.
2. The verdict is `accepted`.
3. The reviewer holds an enabled `verifier` slot of this team, and is neither the owner nor the Leader. (Note: `audit_merges.py` checks only the literal role `verifier`, even if a repository scope customized `verifier_roles`.)
4. The reviewer is the slot's current occupant.

| Line | Meaning |
|---|---|
| `PR #N merged with exact-head acceptance.` | Good. |
| `PR #N merged without proven exact-head acceptance.` | Investigate. A bad merge is reverted by the Supervisor, with the reason recorded. |
| `PR #N is open without proven exact-head acceptance.` | The PR must not merge yet. |
| `PR #N lacks a unique work item in the selected scope.` | Zero work items or more than one work item match the PR. The script prints the same line for both. Investigate the mapping and keep the finding. The exit code stays 1, and `--restore-hold` skips the PR. List a release PR separately only after you have established its exception independently. |
| `PR #N hold restored.` | Only with `--restore-hold`. The script checked the PR again first. |

The exit code is `0` for no finding, `1` for a review gap, and `2` for a setup or evidence error. With two verifiers, a verdict from either current verifier counts.

The product does not store the accepted head on the merge record. The audit compares GitHub's reported head with the evidence at the time of the audit.

### The recovery merge

Merge by hand only when the daily automatic merge cap is the sole reason that a PR waits. Do all of these checks, at the same head, in this order:

1. The work item note ends with `[auto_merge_cap_reached: n of N automatic merges in the last 24 hours]`. This is the cap-specific notice. Read [When automatic merge does not fire](/autonomy#when-automatic-merge-does-not-fire). Another notice, such as `[item_not_eligible: escalated: ...]`, is a different reason. Stop and keep the human gate.
2. The PR is not a draft, has no hold label, and targets the intended base branch of the intended repository.
3. A current independent verifier accepted that exact head, and the Leader's approval of the item is current. Read both again now. Also read the team's current holds.
4. Every latest required check for that head is `completed` and `success`, and all of them are present. Count them.

Then run `gh pr merge N --merge --match-head-commit HEAD_SHA`. The head guard refuses if anything was pushed. Add this PR comment: "Recorded Supervisor recovery merge: the daily auto-merge cap is reached. The verifier accepted this exact head (`HEAD8`) and every latest required check is green." Add a line to the Supervisor's notes. Never merge by hand for any other reason. Use it only within your recorded delegation. It grants no other merge authority.

## Split an issue

1. The Leader proposes the split by Mail: the parts, each with a title, a body and its lane.
2. The Supervisor writes a plan file and runs the helper. The default is a dry run.
3. After a part's PR has merged, the Supervisor ends the original item through the product.

```sh
python3 -B scripts/supervisor/split.py --plan plan.json            # dry run: reads only
python3 -B scripts/supervisor/split.py --plan plan.json --execute  # writes to GitHub
```

| Option | Meaning |
|---|---|
| `--plan` | The plan file. Required. |
| `--execute` | Write to GitHub. Without it the helper only reads. |
| `--ready-label` | The label to remove from the original. Defaults to `synth-city-v44-ready`; pass `--ready-label <your-dispatch-label>` explicitly if your repository scope uses a different ready label (such as the default `albiex-synth-city-ready`). |

The plan file is JSON of up to 65536 bytes.

| Field | Meaning |
|---|---|
| `repo` | `owner/name`. |
| `original` | The issue number to split. It must be open. |
| `milestone` | The milestone for the parts. Optional when the original has one. |
| `parts` | One to ten objects with `title`, `body`, `lane` (a label) and `priority` (1 to 999). |
| `end_stopped` | Optional: `preset`, `item`, `generation` (64 hex characters or null) and `revision`. They fill in the printed request. |

With `--execute` the helper files each part that is not yet filed, with a hidden marker so that a second run never files it twice. It removes the ready label from the original and comments the list of parts. It never closes the original and never ends its work item. It prints the `end-stopped` request to send later, without a credential. A managed Supervisor sends it from its pane with `python -m mcp_shim.supervisor_api` (in `backend/`). Otherwise an admin sends it. The exit code is `0` for success, `1` when the scan of existing issues was incomplete, and `2` for an error.

Follow these rules for splits:

- **Never close an issue whose work item is not terminal.** The poll can lose admissions otherwise. A split is the one case where the original is superseded on purpose.
- **Never hold a queue by removing ready labels.** Removing the label during an attempt escalates the item. Change `priority:N`, or turn autonomy off.

## Upgrade the factory

Use [maintainer messages](/guide/maintainer-guide) to ask the maintainer for help. Check any claim in a reply against the factory's current state and your authority before acting.

Use the supported maintenance operation. Do not write a new deployment script. The sequence, the profile and the request files are in the [playbook, section 9](/guide/supervised-factory-playbook#_9-stop-safely-for-factory-maintenance).

1. Turn autonomy off on the team. Wait until no item is dispatched or verifying, or use the maintenance operation with a checkpoint from each active owner.
2. Run `scripts/factory-maintenance.py upgrade` with the profile and the request. The operation takes a consistent database backup, changes the reviewed source and starts the controller. It returns `deployed_paused`.
3. Check the deployed version and `GET /api/v1/health`. Re-apply the Agent Mail hooks for the agent user's harnesses if the upgrade needs it.
4. Re-enable the scope as well as autonomy if a guard stop disabled it. Check that `last_polled_at` advances.
5. Check the fixed behaviour live and record the result on its issue.

To roll back, use the operation record and the matching code, UI and database backup. Keep the factory paused until the version and process state are known. For an accepted base update without a global pause, use `integration-update`, as the playbook describes.

## Recovery operations

These routes need a signed-in person, or the emergency key in the header `x-synth-city-operator-token`. A Supervisor never uses the key. An external Supervisor asks a person to make the call. A managed Supervisor can send `end-stopped` from its pane, when its owner is an admin and it acts for the team. Read the answer of each call before you go on.

- **Merge an accepted delivery on an escalated item** (for example when a code PR was accepted on its exact head and passes every merge gate, but its attempt escalated after budget exhaustion). It needs an admin: `POST /api/v1/agent-teams/presets/PRESET/work-items/ITEM/merge-accepted-delivery` with `{"expected_head_sha": "<40-char-lowercase-hex-sha>"}`. Synth City re-checks autonomy, `auto` merge policy, HOLD markers, daily merge cap, active Leader approval, exact-head verifier acceptance, review hold absence, and green required checks before merging through GitHub rather than hand-merging.
- **Finalize a merged item** that did not settle. It needs an admin: `POST /api/v1/agent-teams/presets/PRESET/work-items/ITEM/finalize-merged`. Send `{"dry_run": true}` first. A real call sends the returned `expected_context_sha256`, an `operation_id` and a `reason` of up to 240 characters.
- **End a stopped item**. It needs a Director of the team, or an admin: `POST /api/v1/agent-teams/presets/PRESET/work-items/ITEM/end-stopped`. Send `operation_id`, `expected_dispatch_generation` (64 hex characters, or null), `expected_scope_revision` (the item's `active_scope_revision`), `reason`, and an outcome. Use `deferred` with `target_milestone`, or `superseded` with `superseding_pr_number`. The PR must differ from the item's own PR.
- **Free a stale workspace**. It needs a Director of the team: `POST /api/v1/agent-teams/github-scopes/SCOPE/workspaces/WORKSPACE/force-release`. The call measures the dirty paths and the unpushed commits and releases the lease in one step, so the answer comes too late to save work. Before the call, inspect the exact lease and its workspace for dirty paths and unpushed commits, with the authorized identity. Preserve unpublished work, or record an explicit decision to discard it. Use the call only when the owner has stopped. Then send `force: true`, the lease's `expected_leased_at` and a `reason`, and read `unpushed_commits` and `discarded_paths` in the answer to confirm what was lost.

If the factory answers `The old Supervisor may still run`, see [Recover a stale Supervisor process](/guide/troubleshooting#stale-supervisor-process).

## Gaps found in the product

The v4.2 and v4.3 practice found things that the product does not yet provide. Each has a workaround here.

| Gap | Workaround |
|---|---|
| A merge-audit read in the product | `audit_merges.py` with the evidence file. |
| A quota view for Claude, Codex and GitHub | The manual quota steps in the check-in. |
| A finding for an idle member with a pending decision | The `activity` step and the member's Mail. |

File a separate issue for a gap. Do not add a product route in a Supervisor change.
