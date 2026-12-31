# Configure the factory

This page tells an operator what to set, and in which order, after the installation. Read [Start here: how Synth City works](/guide/how-it-works) first. It explains the ideas and the words. The [Glossary](/guide/glossary) defines each term.

Each section links to the reference page that has the details. This page does not repeat them. Ports, paths, user names, labels and repository names in the examples are examples. Use your own.

## Day one, in order

1. **Sign-in and server settings.** [Sign in](/guide/users-and-team-directors#signing-in-and-out) as an admin. Set the GitHub token (`GITHUB_TOKEN`) in `backend/.env`, restrict permissions with `chmod 600 backend/.env`, and restart the backend. See [Server settings](#server-settings).
2. **GitHub and local checkout.** Create the labels, make sure CI runs on pull requests (PRs) into your base branch, clone the target repository under `$HOME`, and run `gh auth login` as the agent user (ambient mode; see [Which GitHub account the factory uses](#which-github-account-the-factory-uses)). See [GitHub: labels, branch and CI](#github-labels-branch-and-ci).
3. **Agent Mail.** Connect Agent Mail for each harness (agent program) you plan to use from **Harnesses → `<harness>` → Set up** (Pi and oh-my-pi have no **Set up** button: Synth City adds Agent Mail at launch, and their harness page checks readiness; for Antigravity CLI, **Set up** does not unblock team readiness). See [Harnesses](/features/harnesses) and [Agent Mail](/features/agent-mail).
4. **Team.** Create a team, add its slots and choose the Leader. See [The team](#the-team) and [Slots](#slots-one-per-team-member).
5. **Repository scope.** Add a repository scope. Save it disabled. See [The repository scope](#the-repository-scope).
6. **Policies.** Set the delivery policy and the continuation policy. See [Delivery policy](#delivery-policy) and [Continuation policy](#continuation-policy).
7. **Workspaces.** Enabling a repository scope automatically provisions sibling dispatch workspaces (`dispatch-1`, `dispatch-2`, …) up to `max_concurrent_dispatched`; you can also register or adopt workspaces manually beforehand. See [Dispatch workspaces](#dispatch-workspaces).
8. **Launch.** Launch the team and check that each member is ready.
9. **Readiness.** Read the activation readiness of the scope. Resolve every blocker.
10. **Review.** Look at the other enabled scopes of the team, and at overlaps with other teams. Turning team autonomy on resumes every enabled scope of the team.
11. **Autonomy.** Turn team autonomy on. Then enable the scope. Use low concurrency. Watch the first item from plan to merge.
12. **Ready labels.** Add the ready label to the first issues.

The guided setup on the [Repositories](/features/repositories) page (**Add a repository**) handles steps 4, 5 and 8 for you (creating or choosing a team, configuring the repository scope, merge policy and test suites, and reviewing launch). It saves the new scope disabled and keeps saving, launching and activating as separate, reviewed actions. Configure delivery policy, required checks and recovery limits on the repository's settings page afterwards. See [Turn it on](#turn-it-on).

## Server settings

These settings live in `backend/.env`. Nothing here is needed to start Synth City. They matter when you run teams and autonomy. Setting names are not case-sensitive: `operator_token` and `OPERATOR_TOKEN` are the same setting.

The backend reads `.env` from its working folder (`backend/` when started with `./scripts/dev.sh`). Real environment variables override the file. A setting that holds a list needs a JSON value, for example `GITHUB_COORDINATION_HOLD_PATHS=["/path/to/HOLD.json"]`.

```bash
# From the repository root: create backend/.env safely
(umask 077; touch backend/.env)
chmod 600 backend/.env
# Then add GITHUB_TOKEN=... in an editor so your GitHub token stays out of shell history
```

| Setting | Default & example | What it decides |
|---|---|---|
| `OPERATOR_TOKEN` | Default: empty<br>Example: output of `openssl rand -hex 32` | Optional. The emergency key, which some pages call the **Director key**, sent in API calls as `X-Synth-City-Operator-Token`. It acts as the bootstrap admin; see [Users and team Directors](/guide/users-and-team-directors#the-emergency-operator-key). Signed-in admins and Directors do not need it. Some administrator scripts do. |
| `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN` | Default: empty<br>Example: the two tokens of one Slack app | Chat with a Supervisor in Slack. See [Connect Slack](/guide/connect-slack). |
| `SUPERVISOR_PERMISSION_MODES` | Default: `unattended,ask` | The [permission modes](/guide/supervisor-guide#permission-limits) that a Supervisor may be started in. The first one is the default. |
| `GITHUB_TOKEN` | Default: empty<br>Example: a token with access to the repository | Polls issues, PRs and checks, and merges. Autonomy needs it. |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_APP_BOT_LOGIN` | Default: empty | Optional. Set all three to let the factory act as a GitHub App. A partial set is an error. |
| `HOST`, `PORT` | Default: loopback, `8000`<br>Example: loopback, `8011` | `PORT` is the port that agents use to call back (the Mail shim and the git credential helper). The address that the backend listens on comes from the command that starts it (`--host`, `--port`). Keep it on localhost. |
| `DATABASE_URL` | Default: `sqlite+aiosqlite:///./synth_city.db`<br>Example: a path in your state folder | The path is relative to the working folder. Use an absolute path on a factory. |
| `HARNESS_AGENT_USER` | Default: none<br>Example: `agentuser` | The user whose `~/.claude` folder the Harnesses pages show as "global". Use it when the agents run as another user. The Harnesses pages then show the Claude Code version that an agent launch starts. They can prove this only with the shipped `controller-tmux` and `agent-tmux` wrappers (only the installation's paths, user and environment values can differ). The agent user's shell must be `sh`, `dash` or `bash` in `/bin` or `/usr/bin`, and no `tmux.conf` can exist. Otherwise the version is unknown. The version is also unknown when an access control list is on the path to a copy. An additional security policy, such as AppArmor, can stop the launch or change which copy starts, and the pages do not check such a policy. The pages also do not see a tmux server that starts with `-f`, or a change made inside a running tmux server. |
| `GITHUB_DISPATCH_INTERVAL_SECONDS` | Default: `60` | How often the watcher polls GitHub. |
| `GITHUB_MIN_AVAILABLE_MEMORY_MB` | Default: `3000` | Dispatch waits while the available memory (`MemAvailable`) is below this value. |
| `GITHUB_LEADER_ACK_TIMEOUT_SECONDS`, `GITHUB_LEADER_ACK_MAX_WAIT_SECONDS` | Default: `300`, `1800` | How long the Leader has to answer a plan. Each team can override them. See [The team](#the-team). |
| `GITHUB_OWNER_IDLE_TIMEOUT_SECONDS` | Default: `900` | When an idle builder gets a nudge. Each team can override this in **Edit team → Work settings**. |
| `MAIL_REQUEST_UNANSWERED_SECONDS` | Default: `1200` | When an unanswered Mail request counts as stalled (60 to 86400). Each team can override this in **Edit team → Work settings**. |
| `GITHUB_COORDINATION_HOLD_PATHS` | Default: empty list<br>Example: `["/path/to/HOLD.json"]` | An emergency stop. While any listed file exists, new dispatch, automatic merge, reminders and Leader coordination hold. Agents that already run keep running. Use absolute paths. |
| `GITHUB_PUBLISH_SUMMARIES_ENABLED` | Default: `false`<br>Example: `true` | Synth City keeps one comment on each PR that shows the head, the checks, the review verdict and the remaining work. It edits that comment in place. Each team can override this in **Edit team → Work settings**. |

::: tip Why so many timers?
An agent cannot tell you that it is stuck. It stops talking. Synth City watches for silence, not for errors. Each timer means: after this long without news, do something. It nudges the builder, reminds the Leader, tells the Supervisor or escalates. Change a timer only after you have seen a real problem.
:::

These timers and limits change rarely. The default value is in brackets.

- `GITHUB_CHECK_SIGNAL_GRACE_SECONDS` (120), `GITHUB_OWNER_REGISTRATION_GRACE_SECONDS` (120), `GITHUB_NUDGE_GRACE_SECONDS` (180; per-team override available)
- `GITHUB_DESIGN_ACK_MULTIPLIER` (3): design issues get this multiple of the Leader windows.
- `GITHUB_TEAM_IDLE_TIMEOUT_SECONDS` (1800), `WAKE_FOLLOWUP_ENABLED` (true), `WAKE_FOLLOWUP_DELAY_SECONDS` (120) — each can be overridden per team in **Edit team → Work settings**.
- `GITHUB_STALE_LEASE_BACKSTOP_SECONDS` (21600), `GITHUB_BRIEF_DELIVERY_MAX_NUDGES` (2), `GITHUB_CONTINUATION_PROPOSAL_EXPIRY_SECONDS` (3600)
- Three `…_NUDGE_COOLDOWN_SECONDS` settings (180 each).
- `BRIDGE_ATTACHMENT_*`: where pasted images are kept, and their limits (10 MB each, 7 days, 100 for each session each day).

## GitHub: labels, branch and CI

The factory reads labels. It does not read minds. A label is visible on the issue, it has a history, and anyone can change it from any device. You steer the factory by changing labels.

| GitHub item | Example | Effect |
|---|---|---|
| **Ready label** (`dispatch_label`) | `my-project-ready` | Adding it queues the issue. Removing it while the item is pending or running escalates the item. Upper and lower case make no difference, as on GitHub. |
| **Design label** (`design_label`) | `my-project-design` | The issue becomes a design item. A person always reviews a design PR. |
| **Review hold label** (`review_hold_label`) | `my-project-review-hold` | While the PR or its issue has this label, automatic merge waits. The backend only reads the label. People and agents add and remove it. |
| **Area labels** | `area-core`, `area-ui` | Routing. Among eligible enabled builders whose capability tier allows the issue's difficulty and whose `area_labels` include one of the issue's labels, Synth City picks the first free builder without session ambiguity in roster order (falling back to the first matching builder in roster order if all matching builders are busy). The match is exact and case-sensitive. A team without area labels and expertise texts needs no label on the issue: any builder that may take the difficulty takes it, except slots with a reviewer role. As soon as one enabled builder has either, each issue needs an area label. If none matches, the issue stays pending with `no_eligible_owner` (or `difficulty_above_tier` when capability tier excludes all matches). |
| **Difficulty labels** | `difficulty:low`, `difficulty:medium`, `difficulty:high` | Only builders whose capability tier allows the difficulty can get the issue. See [Slots](#slots-one-per-team-member). |
| **Priority labels** | `priority:1` to `priority:9999` | Queue order. The lowest number goes first. An issue without a priority label goes after all the others. |
| **Milestone** | `v1.0` | The team's `backlog_milestone`. The team admits only issues in that milestone. See [The team](#the-team). |
| **Base branch** | `release/v1.0` | Where PRs go. Its CI must run on PRs into that branch. If CI does not run, no checks appear and nothing merges. |
| **CI checks** | five job names | The checks that the delivery policy names in `required_checks`. See [Delivery policy](#delivery-policy). |

::: tip Lanes
Give each builder its own area label, and give each issue one area label and one priority. Two builders then rarely work on the same part of the code, and the queue stays clear. In a team with area labels, an issue without one is never picked up. That keeps tracking issues out of the queue.
:::

Never hold a queue by removing ready labels, because that escalates items. Give an item a higher priority number instead, or turn autonomy off. See [Autonomous GitHub Dispatch](/autonomy).

## Which GitHub account the factory uses

Every action on GitHub is done as some account. The factory has three kinds of actor. You choose the account for each of them.

| GitHub action | Done by | As which account |
|---|---|---|
| Read issues, PRs and checks, for the setup check, the polls and the automatic merge | The backend | The owner of `GITHUB_TOKEN`, also in App mode |
| Merge, and close an issue after a merge | The backend | The owner of `GITHUB_TOKEN`, also in App mode |
| Push the branch | The builder | **Ambient mode:** the agent user's own `git` and `gh` login. **App mode:** a short-lived App token from a credential helper. The helper works only while the builder holds the lease of its workspace. |
| Open the draft PR | The builder (ambient mode), or the backend (App mode) | Ambient mode: the agent's login. App mode: the App's bot. |
| Add or remove labels, and comment | The builder or the verifier, with `gh` | The agent user's `gh` login |
| Author of a commit | The builder | Not a GitHub account. It is the slot identity that the backend writes into the workspace. |

The mode is a field of the repository scope: `github_auth_mode` is `unknown` (the default), `ambient` or `app`. It is not a server setting. With `unknown`, the first dispatch uses `app` when the App settings are complete and the App is installed on the repository. Otherwise it uses `ambient`.

Three choices work, from simple to strong:

| | Your own account | A machine user | A GitHub App |
|---|---|---|---|
| What it is | Your own login, for the agents and for `GITHUB_TOKEN` | A separate GitHub account for the factory, invited to the factory's repositories only | An App that you create and install on the repositories. Synth City makes short-lived tokens from its private key. |
| Setup | None | A new account, an invitation with **Write** access (not Admin), and a token (see [Which token](#which-token)) | Create the App, keep its key, install it, and set the three `GITHUB_APP_*` settings |
| If it is misused | Everything that you can do | Only the factory's repositories | Only the installed repositories, and pushes only while a lease is held |
| Who did what on GitHub | You cannot tell your actions from the factory's | The factory's account and yours are separate | The bot and people are separate |
| Good for | A trial on a test repository | A first real factory | A long-running factory, or several teams |

::: tip Recommendation
Use a machine user for a dedicated factory from the first day. Invite it only to the factory's repositories: that limits what its token can reach.

Log the agent user in as that account (`gh auth login`, as the agent user). Use a token of the same account for `GITHUB_TOKEN`. Never give the agents an Owner or an Admin token. Keep branch protection with required checks on your main branch as a safety net.
:::

In App mode the backend still uses `GITHUB_TOKEN` for polling and for the merge call. With Auto merge policy it needs write access to contents, to merge, and to issues, for comments and to close them. Read access to pull requests is enough. A read-only token works only with Human merge policy, and then the backend cannot close issues.

### Which token

GitHub has two kinds of personal token. Which one works for `GITHUB_TOKEN` depends on the repository:

| Repository | Token for `GITHUB_TOKEN` |
|---|---|
| Private | A **classic** token with the `repo` scope |
| Public, and the account is only an invited collaborator (not the owner, not a member of the organisation) | A **classic** token with the `public_repo` scope |
| Public, and the account owns it or is a member of its organisation | A **fine-grained** token, only for the factory's repositories |

The reason: GitHub [does not support the Checks API](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations) for fine-grained tokens, and offers no "Checks" permission for them. In a public repository everyone can read the checks, so nothing is missing. In a private one, the factory cannot see that a check passed, and it cannot merge. The setup check says so (`checks_not_readable`). The same GitHub page lists the limit for invited collaborators.

The factory and its agents do different things on GitHub. When one account does both, its fine-grained token needs both columns:

| Permission | `GITHUB_TOKEN` (the backend) | The agents' login (ambient mode) |
|---|---|---|
| Contents | Read and write, to merge | Read and write, to push branches |
| Pull requests | Read | Read and write, to open PRs and mark them ready |
| Issues | Read and write, for labels and comments, also on PRs, and to close an issue | Read and write, for labels and comments |
| Commit statuses | Read | Read |
| Actions | Read, for workflow runs and jobs | Read. A fine-grained token can then list the workflow runs of a private repository, but not its check runs. Another service that reports only check runs stays invisible to the agents. |
| Workflows | Not needed | Read and write, only when agents change files in `.github/workflows/`. A classic token needs the `workflow` scope for this. |
| Metadata | Read, set by GitHub | Read, set by GitHub |

::: warning A classic token with `repo` reaches every repository of its account
With your own account, that includes all your private repositories. Use a machine user that is invited only to the factory's repositories. Give the token an expiry date.
:::

### Private repositories

The factory works with private repositories. Before the first issue, check these points:

- **The token of the backend.** `GITHUB_TOKEN` is a classic token with the `repo` scope, as above. App settings do not replace it: the setup check and the check before an automatic merge use `GITHUB_TOKEN` in App mode too.
- **The login of the agents.** It is separate from `GITHUB_TOKEN`. In ambient mode, this account needs push access to the repository. In App mode, the App pushes the branch. It can be a fine-grained token when the account owns the repository or is a member of its organisation. An organisation can require approval of the token first. The normal browser login of `gh auth login` works too.
- **Protection of the main branch.** On the free GitHub plan, a private repository has no branch protection and no rulesets. The factory still waits for the checks before it merges by itself. But GitHub does not stop a person, or an agent with write access, from merging with a failed check or pushing to the main branch. Use the merge policy **Human** at the start, or a plan that includes branch protection.
- **Cost of the checks.** Standard GitHub-hosted runners are free in public repositories. In private ones, they use the included allowance of your plan, and then cost money. The triggers in your workflow files decide which pushes start a run, and a factory pushes often, so look at the usage after the first day. A [self-hosted runner](https://docs.github.com/en/actions/concepts/runners/self-hosted-runners) does not use the allowance, but it runs the agents' code on your machine.
- **Who can read the code.** GitHub stores the code and the PRs. The agents send parts of the code to the providers of their models. Everybody who can sign in to Synth City can see issue titles, plans and messages. Add only people who may see the private repository.

## The team

A team is a preset: a roster of slots with one Leader, and the campaign settings. One team for each campaign is a good habit.

| Field | Default & example | What it decides |
|---|---|---|
| `name` | Default: none<br>Example: `my-project-v1` | Unique. |
| `description` | Default: none<br>Example: "the first release" | Shown on the Teams page and to agents. |
| `backlog_milestone` | Default: none<br>Example: `v1.0` | The team admits only issues in this GitHub milestone. An issue in another milestone is deferred. Overview shows the progress of the milestone. Two teams on one repository must not claim the same milestone: neither would dispatch. |
| `parent_issue_url` | Default: none<br>Example: URL of a tracking issue | A fallback for progress: the backlog reader uses the milestone of that issue. It must be an HTTPS GitHub issue URL. |
| `planned_decisions` | Default: none<br>Up to 12 entries (`later`, `now`, `done`) | Your own list of decisions for the campaign. Overview shows it. |
| `leader_ack_timeout_seconds`, `leader_ack_max_wait_seconds` | Default: server default (`300`, `1800`) | How long the Leader has to answer a plan request (30 to 86400). The maximum must not be below the timeout. |
| **Leader** (`PUT …/presets/{id}/leader`) | Default: none<br>Example: the Leader slot | The Leader approves plans. It never owns an issue. You can change it only while autonomy is off and the team is quiet (no dispatched item, pending approval or leased workspace). |
| `autonomy_enabled` | Default: `false`<br>Example: `false` until launch | The master switch for dispatch. Turning it on needs an enabled Leader slot. |

On the **Teams** page, **Edit team → Work settings** edits per-team overrides for `mail_request_unanswered_seconds`, `github_team_idle_timeout_seconds`, `github_owner_idle_timeout_seconds`, `github_nudge_grace_seconds`, `wake_followup_enabled`, `wake_followup_delay_seconds` and `github_publish_summaries_enabled`. The UI shows the milestone, planned decisions and Leader timers, but does not edit them; change those with `PATCH /api/v1/agent-teams/presets/{preset_id}` and Team Director authority: a Director assigned to the team, or the emergency key (`X-Synth-City-Operator-Token`). See the [Agent Teams API](/api/agent-teams).

::: tip Why a Leader, and why a deadline?
Builders are good at doing, but not at judging scope. They tend to do too much. The Leader reads each plan before any code exists, when a correction is cheap. It never builds, so it never approves its own work.

A plan request blocks a builder. After `leader_ack_timeout_seconds` the Leader gets a reminder, and a bound Supervisor gets a notice. After `leader_ack_max_wait_seconds` an inactive Leader's request can end, so a busy or broken Leader cannot hold builders for ever.
:::

::: tip Duplicate a team
Duplicate the last team for a new campaign. `POST /api/v1/agent-teams/presets/{preset_id}/duplicate` copies the description, the milestone, the planned decisions, the Leader timers and every slot with its charter and launch options. It maps the Leader to the new slot. It does **not** copy autonomy (the copy is off), the Supervisor binding or any repository scope. It also keeps each `session_id`. Clear every copied `session_id`, so that each member starts a new conversation.
:::

## Slots: one per team member

A slot is one seat in the team. The agent in it is the member. Add the slots on the Teams page or in the guided setup. See [Teams](/features/agent-teams).

| Field | Default & example | What it decides |
|---|---|---|
| `display_name` | Required<br>Example: `Builder 1 (core)` | Shown everywhere. Name the role and the model. |
| `provider` | Default: `codex-cli`<br>Example: `claude-code` | The harness: `claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli` or `antigravity-cli` (team launch stays blocked for `antigravity-cli`). `omp-cli` (`oh-my-pi`) is registered for isolated loopback-stub trials only; real-provider launches remain blocked pending a separate decision. |
| `role` | Default: none<br>Example: `coordinator`, `implementer`, `verifier` | Free text. Two values have a meaning in the code. A `coordinator` slot never gets routed work. A `verifier` slot can accept a head for automatic merge. The Leader is chosen with the Leader field, not with the role. |
| `repo_path` | Required<br>Example: `/home/agentuser/work/build-1` | The member's own folder. It must be an absolute path under the home folder. Keep it in the same repository as the scope. |
| `area_labels` | Default: none<br>Example: `["area-core"]` | Routing: which issues this builder takes. If no builder of the team has area labels or an `expertise` text, any builder takes any issue. |
| `capability_tier` | Default: unset (counts as high)<br>Example: `medium` | `low`, `medium` or `high`. With difficulty labels, only slots whose tier allows the difficulty get the issue. Otherwise the issue stays pending with `difficulty_above_tier`. |
| `charter` | Default: none<br>Example: member rules in plain sentences | **The most important field.** See [Recommended charter practices](#recommended-charter-practices). |
| `bootstrap_prompt` | Default: none<br>Example: "Read your charter, then the open issues." | When set, it replaces the default first message. The Leader instructions and the delivery defaults are still added. |
| `launch_mode` | Default: `plain`<br>Example: `plain`, then `resume` | `plain` starts a new conversation. `resume` continues a saved one. See below. |
| `launch_options` | Default: `{}`<br>See the next table | Flags for the harness. |
| `controlled_language_enabled` | Default: `true` | Asks the agent to write short ASD-STE100 sentences. |
| `expertise` | Default: none | Stored. It does **not** route work. Use area labels. A text here also means that issues need an area label. |
| `enabled` | Default: `true` | A disabled slot gets no work and cannot accept a review. You cannot disable the Leader slot. |
| `ui_color`, `position` | Default: none<br>Example: `blue` | Display only. The color is one of blue, purple, green, amber, red, cyan or slate. |

::: tip Why must a different agent verify the work?
An agent that reviews its own work sees what it meant to write, not what it wrote. So the owner of an item and the Leader can never accept a PR. Only an enabled slot with the role `verifier`, in the same team, can. The acceptance is tied to one exact commit (the head), because a push after the review could add code that nobody reviewed. After a push, the item shows "Head changed since acceptance", and automatic merge waits until a verifier accepts the new head.
:::

### Plain or resume?

`plain` starts a new conversation. The agent knows only its charter and its first message. `resume` continues a saved conversation (`session_id`) with everything that the agent learned.

- **Claude Code:** the modes are `plain`, `worktree` (needs `launch_options.worktree_name`) and `resume`. After a plain launch, Synth City writes the new `session_id` into the slot and switches the slot to `resume`.
- **Codex CLI:** the modes are `plain`, `resume` and `fork`. After a plain launch, Synth City captures the new rollout `session_id` from the bound process, writes it into the slot and switches the slot to `resume` automatically, and observes native activity directly on that plain-launched session once captured. Non-plain Codex starts without a pinned `session_id` report `restart_needed_for_observation` until restarted through Synth City.
- **OpenCode CLI and oh-my-pi (isolated trials):** `plain` and `resume`; Synth City switches the slot to `resume` automatically when a session id is saved on launch.
- **Muse Code and Antigravity CLI:** `plain` and `resume`; after capturing a newly discovered session id on first launch, Synth City switches the slot to `resume` and reports `restart_needed_for_observation` until restarted through Synth City.
- **GitHub Copilot CLI and Pi:** `plain` and `resume`.

### Launch options

A key that belongs to the other harness is refused with `Unsupported launch_options for <provider>`. A `model` must be a concrete model id.

| Option | Claude Code | Codex CLI |
|---|---|---|
| `model` | `--model` (a concrete model id) | `--model` (a concrete model id) |
| `reasoning_effort` | `--effort`: `low`, `medium`, `high`, `xhigh`, `max` (for example `high`) | `model_reasoning_effort`: `low`, `medium`, `high`, `xhigh` (for example `high`) |
| `skip_permissions` | `--dangerously-skip-permissions` (`true` for unattended members) | not accepted |
| `dangerously_bypass_approvals_and_sandbox` | not accepted | bypass approvals and sandbox (`true` for unattended members) |
| `sandbox`, `approval_policy` | not accepted | `--sandbox`, `--ask-for-approval` (limits instead of the bypass) |
| `no_alt_screen` | — | `--no-alt-screen` (`true` keeps the pane readable) |
| `session_id` | `--resume <id>` in `resume` mode (set after first launch) | resumes that session (`fork <id>` in `fork` mode; set after first launch) |
| `use_last` | — | `resume --last` (`false` for team members) |
| `profile` | — | `--profile` (a Codex profile name) |
| `prompt` | the last argument (optional) | the last argument (optional) |

::: warning Unattended members
An unattended member must never wait for a person to answer a permission prompt. A member that stops at a prompt waits for no one.

- **Claude Code:** set `skip_permissions`. It removes the permission prompts.
- **Codex CLI:** you have two choices. `dangerously_bypass_approvals_and_sandbox` removes both the prompts and the sandbox. Or set `sandbox` and `approval_policy` instead. The sandbox limits what the member can touch, and the approval policy decides when Codex asks. Synth City passes both values to Codex and does not check them. Use the values that the Codex CLI help lists. Choose an approval policy that never asks, and a sandbox that still lets the member write in its workspace and reach GitHub.

A sandbox that blocks a needed action stops the member, so test one item before you leave the team unattended. With the bypass, the charter, the review hold and the verifier carry the safety. With a sandbox, the sandbox carries part of it.
:::

### Recommended charter practices

Synth City ships charter templates for the Leader, the builders and the reviewers. Guided setup offers them with **Start from a template**. See [Charter templates](/features/charter-templates). These practices have worked in earlier campaigns.

| Practice | Why |
|---|---|
| Keep a plan to about 60 active minutes. The scope enforces its plan limit, and a plan over the limit is refused with `plan_estimate_exceeds_limit`. | Big plans fail review and stall. Split them. |
| Run focused tests locally. Run the full suites on CI. | Builders do not wait for the full suites. CI runs them while the verifier reviews. |
| Put a test evidence block in every handoff. | The verifier trusts the run without repeating it. |
| Put the review hold label on every PR. The accepting verifier removes it. | The backend blocks automatic merge while the label is on the PR or the issue. Who removes it is a team rule. |
| Never use interactive question tools. | No one answers, and the agent waits for hours. |
| Send each question to the right place: plans to the Leader, incidents to the Supervisor, roster, model, budget and release questions to the Director. | A question goes to whoever can decide. |
| Never use `pkill` or pattern kills. | All members can share one operating system user. |
| PRs target the release branch, never the main branch. | Nothing reaches the main branch before the release. |

## The repository scope

A repository scope is one team's watch on one GitHub repository. Add it on the [Repositories](/features/repositories) page (guided setup), or with `POST /api/v1/agent-teams/presets/{preset_id}/github-scopes`. A team has one scope for each exact owner and name of a repository. See [Repositories](/features/repositories) for the definition.

| Field | Default & example | What it decides |
|---|---|---|
| `repo_owner`, `repo_name` | Required<br>Example: `example-org`, `example-repo` | The GitHub repository. Use the same spelling every time. |
| `repo_path` | Required<br>Example: `/home/agentuser/work/main-clone` | An existing main clone (the primary checkout). The dispatch workspaces are created beside it. |
| `base_ref` | Default: `origin/HEAD`<br>Example: `origin/release/v1.0` | What each item branches from, and where its PR goes. |
| `dispatch_label` | Default: `albiex-synth-city-ready`<br>Example: `my-project-ready` | The ready label. |
| `other_ready_labels` | Default: none<br>Example: `["other-project-ready"]` | Ready labels of other factories, up to five, never the own one. An issue that also has one of them waits until a person removes one of the two labels. A campaign counts an issue that has one of them as **with another factory**, unless the issue also has the own ready or design label, or this factory worked on it. Such issues are not in the total, and their open ones do not hold the finish. New attempts get six characters of the factory's own id in their branch name, such as `deck/3f9a1c/slot-2/issue-12-g1` in place of `deck/slot-2/issue-12-g1`. Work that is already prepared or running keeps its branch. Set it in the repository settings or by API, in both factories. |
| `design_label` | Default: `albiex-synth-city-design`<br>Example: `my-project-design` | The design label. |
| `review_hold_label` | Default: none<br>Example: `my-project-review-hold` | Blocks automatic merge while it is on the PR or the issue. |
| `merge_policy` | Default: `human`<br>Example: `auto` | `human`: PRs wait for a person. `auto`: the backend merges when the required checks are green, a verifier accepted the exact head and no hold label is on. |
| `max_auto_merges_per_day` | Default: `5`<br>Example: `10` | A cap on automatic merges in 24 hours. |
| `merge_check_wait_minutes` | Default: `60`<br>Example: `30` | Minutes a pending check may delay automatic merge before human fallback (1 to 1440). |
| `max_concurrent_dispatched` | Default: `3`<br>Example: `2` | Items that run at the same time. Each one needs its own workspace. |
| `max_item_effort_minutes` | Default: `120` | The effort ceiling of an item (15 to 1440). See below. |
| `effort_extension_cap_minutes` | Default: `30`<br>Example: `15` | Minutes one extension may add (0 to 1440). |
| `effort_extension_cap_percent` | Default: `25`<br>Example: `20` | Percentage of the original effort limit one extension may add (0 to 100). |
| `max_plan_estimate_minutes` | Default: `60` (never above ceiling) | The largest estimate that a first plan may state (15 to 1440). Set it by API. |
| `initial_paths_required` | Default: `false` | When `true`, a first plan must list its files. |
| `max_approval_rounds` | Default: `3` | Plan rounds before the item escalates. |
| `max_verification_retries` | Default: `2` | Verification failures allowed before escalation. This includes failed checks and the controller’s unavailable or unclassifiable PR and check signals. |
| `max_review_rounds` | Default: `4` on new scopes, blank on upgraded scopes | Distinct exact PR heads with a recorded changes-required verdict. A blank setting leaves review rounds unlimited. |
| `github_auth_mode` | Default: `unknown`<br>Example: `ambient` | `ambient` uses the host's login. `app` uses the GitHub App. See [Which GitHub account the factory uses](#which-github-account-the-factory-uses). |
| `builds_out_of_tree`, `build_dir_template`, `build_command_hint`, `max_build_parallelism` | Defaults: `false`, `build`, none, `4` | For compiled projects that build outside the source folder. |
| `enabled` | Default: `true` by API<br>Example: `false` until launch | Whether the watcher polls this scope. Guided setup saves a new scope disabled, with lower limits (one concurrent item, one verification retry, and no automatic merges under Human policy). |

On the **Repositories** page (`/repositories/<scope_id>`), six settings sections provide UI edit dialogs: **Labels and routing** (including design review settings), **Merging and limits** (merge policy, concurrency, approval rounds, review rounds, verification retries, auto-merges a day, build settings, test suites), **Review hold and effort limit**, **Required checks**, **Delivery policy** and **Recovery** (continuation policy). The remaining scope fields (`max_plan_estimate_minutes`, `effort_extension_cap_*`, `merge_check_wait_minutes` and `github_auth_mode`) change via `PATCH /api/v1/agent-teams/github-scopes/{scope_id}` with Team Director authority: a Director assigned to the team, or the emergency key. See [Repositories](/features/repositories) and the [Agent Teams API](/api/agent-teams).

The **Review hold and effort limit** dialog edits nine fields: review hold label, effort ceiling, `initial_paths_required`, the four amendment safety bounds (`max_scope_amendments`, `max_scope_amendment_requests`, `max_amendment_added_paths`, `max_companion_paths`), allowed continuation reasons (`continuation_allowed_reasons`) and verifier roles (`verifier_roles`). Widening any safety bound explains what the increase permits and asks the Director to type `safety_bounds`. Narrowing or decreasing saves with Team Director authority alone.

::: tip Why limits on the scope?
Each limit stops a different kind of runaway.

| Limit | Without it | Example |
|---|---|---|
| `max_concurrent_dispatched` | Builders pile up items that they cannot finish, and the CI queue grows. | `2` is one item for each builder. |
| `max_approval_rounds` | A builder and a Leader argue about a plan for ever. | After 3 rejected plans the item escalates. The issue probably needs a split. |
| `max_verification_retries` | A PR keeps failing verification, and the builder keeps trying. | With `2`, the third counted verification failure escalates. |
| `max_review_rounds` | Review keeps asking for more changes on successive heads. | With `4`, the Leader gets a notice after the third round and the fifth distinct negative head stops work. |
| `max_plan_estimate_minutes` and `max_item_effort_minutes` | Huge plans get approved. | A plan that states 90 minutes is refused with the defaults. Split the issue. |
| `max_auto_merges_per_day` | A bad rule or a broken check merges many PRs before you notice. | Use a low number while you build trust. |
:::

**Review rounds.** Two changes-required verdicts on the same head count as one round, including verdicts from different reviewers. Failed checks and rejected plans use their own counters. The review stop retains the branch, PR and workspace. Its decision evidence includes the findings and source links for each head, the difference in changed lines since the first observed review, and known finding scopes. Reviewers can use the causes `acceptance not met` or `code added in review` to distinguish those scopes. The evidence includes each reviewer's cause, if supplied, and growth is decision evidence. A withdrawn verdict does not count.

**Security findings.** The evidence says for each finding whether it is `security`, `unknown` or `not_security`. A finding is `security` when the verdict is of the kind `security` or has the cause `unsafe change (security, data loss)`. It is `unknown` when it has no cause, when its cause is not one of the built-in causes, or when the causes offered for that verdict did not include the security cause. A team's own `review_causes` never make a finding `not_security`. The evidence also shows each standing security acceptance: the reviewer, the time and the head.

An authorized operator decides with `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/review-round-decision`. Send the stopped attempt's public dispatch generation, the current exact head, an operation ID, a reason and one outcome:

- `allow_more` with `additional_rounds`: work goes on for that number of further rounds.
- `accept_with_follow_up` with `follow_up_issue`, an open issue: work goes on in the same attempt. The head must have a review. No further round is added. The decision is not an acceptance: automatic merge still needs a current independent acceptance of the head and every required check.
- `split` with `part_issue_numbers`, two or more open issues: the factory records the parts and ends the item. The pull request stays open.

A `security` or `unknown` finding refuses `accept_with_follow_up` until the current head has a security acceptance. An independent reviewer records it as an `accepted` verdict with the review kind `security`. It covers the whole head. The factory goes by the order in which it records the verdicts, not by the clock: record this acceptance while the item is stopped, after each finding that blocks (of any cause). A later finding or a later security verdict ends it. A repeat of an earlier verdict records nothing, so give the new one its own summary. The merge gate does not change: it reads the newest acceptance of the head, so this security acceptance can also satisfy it.

The factory reads GitHub before it locks, so a slow GitHub does not block other work. It then checks the caller, the pause, the stop, the evidence, the lease and the security acceptance again under the lock. If one of these changed during the reads, the decision is refused: read the state and send it again. The end action reads the head once: a head that moves after that read does not stop the end, and an ended item cannot merge.

To end the attempt without parts, use the existing end-stopped action with outcome `ended` and `expected_head_sha`, keeping its other inspection requirements. Each decision records the actor, the original stop head and the current head, and sends one Mail to the Leader and the owner. Handoffs remain blocked until the review stop is resolved. The configured verification, independent review and merge gates still apply.

**Effort.** The estimate in the approved plan becomes the effort limit of the item. Reaching it stops nothing. The Leader and the builder each get one message. The Leader can then extend the limit in steps. Each step is bounded by the smaller of the scope's minutes cap and its percentage of the original limit. Setting either cap to zero disables extensions. An extension never goes past `max_item_effort_minutes`. It is a speedometer, not a brake. A plan with no estimate gets the ceiling as its limit.

**Merge policy.** Start with `human` while you learn how your team works. Nothing reaches your branch without your click. Move to `auto` when you trust the verifier and the checks. Design work always waits for a person, whatever the policy.

## Delivery policy

The delivery policy holds the rules of your project for "delivered". It makes Synth City work with any repository and any CI. It belongs to the repository scope. It has a revision number and a history. The **Required checks** dialog on the [Repositories](/features/repositories#required-checks) page edits the list of required checks. The **Delivery policy** dialog on the same page edits the other fields. The API does the same work.

| Field | Default & example | What it decides |
|---|---|---|
| `required_checks` | Default: `[]` (up to 32 entries)<br>Example: job names with `app_slug` `github-actions` | The CI jobs that must succeed on the exact head. **A head with no check runs is not green.** |
| `broad_checks` | Default: `local`<br>Example: `hosted` | `hosted`: the full suites run on CI, and builders run focused tests. It needs `required_checks`. |
| `accepted_base_update` | Default: `disabled`<br>Example: `merge` | Allows an operator integration update (`fast_forward` or `merge`). See below. |
| `owner_contact` | Default: `reports`<br>Example: `native` | `native`: Synth City reads the builder's own session activity. `reports`: it waits for progress reports. |
| `owner_idle_seconds` | Default: unset (server: `900`)<br>Example: `1800` | Idle time before an owner nudge (60 to 86400). |
| `owner_nudge_grace_seconds` | Default: unset (server: `180`)<br>Example: `120` | Grace after a nudge (30 to 3600). |
| `owner_observation_wait_seconds` | Default: unset<br>Example: `60` | A short wait when native evidence is unknown (30 to 1800). It needs `native`. |
| `owner_observation_resume_seconds` | Default: `900` | Native observation timing (60 to 3600). |
| `checkpoint_delay_report_seconds` | Default: `1800`<br>Example: `600` | When a slow checkpoint is reported (60 to 86400). |
| `caller_inventory_required`, `regression_proof_required` | Default: `false` | Ask builders for extra evidence. |

Change the policy with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}/delivery-policy`. The body has `expected_revision`, `policy` and a `reason`. A stale revision returns 409. `GET …/delivery-policy/history` lists the latest 100 changes. A change reaches a running attempt only after `PATCH /api/v1/agent-teams/github-work-items/{item_id}/delivery-policy`. See the [Agent Teams API](/api/agent-teams#delivery-policy-fields-and-attempt-snapshots).

- **`required_checks`.** Your CI can run many jobs. Name the ones that must pass. Other jobs, such as a slow nightly analysis, do not block a merge by themselves. Name each check exactly as GitHub shows it. Write each one as an object with `name` and `app_slug`, for example `{"name": "Unit tests", "app_slug": "github-actions"}`. If a required job is renamed on GitHub, its old name has no run. The policy then shows a missing check, and nothing merges until you update `required_checks` with the new name.
- **`broad_checks: hosted`.** The full suites can take 10 to 20 minutes. With `hosted`, they run on CI while the verifier reviews, so builders do not wait for them.
- **`accepted_base_update`.** While an item runs, other PRs merge into the base branch. Sometimes the builder needs one of them. This setting allows an integration update: the operator command `scripts/factory-maintenance.py integration-update` brings the workspace of the running item up to date with the base, after a checkpoint. The merged PR must be accepted and have every required check. The builder keeps its approval, lease and counters. With `disabled`, use GitHub's **Update branch** on the PR by hand. See the [Supervised Factory Playbook](/guide/supervised-factory-playbook).
- **`owner_contact: native`.** A builder that is busy thinking is not nudged for being silent. Claude Code transcripts and Codex session files show its activity.

## Continuation policy

An item can stop. Synth City then calls it **escalated**. CI can fail twice, a check can never appear, or the effort can run far over the plan. You have two supported ways to go on.

| Option | What you keep or lose |
|---|---|
| Retry from the start | Possible only when the item has no PR. With a PR, the retry is refused (`pr_preserved`). |
| **Continuation** | The same builder keeps the same branch, PR and workspace. It asks for a new, small, approved revision of the work item scope. |

Letting a builder go on outside its approved plan is not a supported way. Work outside the plan needs a new approval: an amendment (healthy item), a continuation (escalated item) or a new issue.

A continuation is possible when the item is escalated, has a PR, and stopped for an allowed reason (by default any of nine reasons: `retry_count_exhausted`, `plan_blocked`, `owner_idle_timeout`, `owner_offline`, `leader_offline`, `leader_ack_timeout`, `continuation_revision_exhausted`, `amendment_budget_exhausted` or `integration_update_conflict`; a repository scope can narrow `continuation_allowed_reasons`). The Leader approves the revision as it approved the first plan.

::: warning Enforced by Synth City
When the builder reports a continuation complete, Synth City compares every changed file with the approved list (`allowed_paths`). A file outside the list is refused with `continuation_paths_out_of_scope`. A file that came from the base branch, or from a recorded integration update, is not refused. A first plan gets a comparison only when it names files (see `initial_paths_required`). Then a file outside the list holds automatic merge (`initial_paths_out_of_scope`). A first plan without a file list has no automatic comparison, and the verifier is the safeguard.
:::

The revision has a phase:

| Phase | For | Rule |
|---|---|---|
| `diagnostic` | Finding out what is wrong | Temporary changes only. They are reverted before the item goes on. |
| `implementation` | Fixing it | The changes stay in the PR. They are reviewed and tested again. |

Without limits, an item could loop for ever. Each limit stops one kind of loop. Set them with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}/continuation-policy`, which needs all six fields, or with the **Recovery** section of the repository settings. The limits count for each attempt.

| Setting (default) | Counts | Stops this loop |
|---|---|---|
| `continuation_enabled` (`false`) | — | When off, an escalated item can only be retried (without a PR) or ended. |
| `max_continuation_revisions` (`6`) | Continuation revisions | "One more try" without end. |
| `max_continuation_failed_heads` (`8`) | Pushes whose checks failed, across all revisions | Pushing guesses until something passes. |
| `max_failed_heads_per_revision` (`2`) | Failed pushes inside one revision (not above the total) | A revision that keeps failing. Ask for a better one. |
| `max_scope_paths` (`32`) | Files and folders that one revision lists | A "small" continuation that becomes a rewrite. |
| `max_scope_commands` (`16`) | Commands that one revision lists | The same, for commands. |

When a limit runs out, the item stays escalated. The Leader or the operator then ends it, or files a follow-up issue.

| Situation | Use | Why |
|---|---|---|
| The item is healthy, and the builder needs one more file | **Amendment**: the Leader approves the extra files. | Nothing failed. The plan grows a little. Default per-attempt limits are 3 approved amendments, 8 requests, 16 added paths and 32 companion paths (configurable per repository scope). |
| The item is escalated, and the next step is small and clear | **Continuation** | It keeps the branch, the PR and the review history. |
| The work is a different or much bigger problem | **A new issue** | A new plan, a new review and honest counts. |
| A review asks for corrections inside the approved files | **None of these**, while the initial approval is active and the item is not escalated. The builder fixes and pushes to the same PR. | The plan already covers it. If a revision was submitted or settled, or the item is escalated, the builder waits for the route that the Leader gives before it edits. |

See [Autonomous GitHub Dispatch](/autonomy) for the details.

## Coordination policy

This policy is optional. The Leader reviews a list of issues and records, for each one, whether it can start. Labels say what is ready. They do not say what depends on what.

| Field | Default | What it decides |
|---|---|---|
| `enabled` | `false` | Turns the policy on. It needs at least one issue. |
| `issue_numbers` | none | Up to 32 issues. |
| `fallback_seconds` | `1800` (300 to 86400) | How long to wait before the Leader gets a new request, if nothing changed. |
| `max_daily_requests` | `12` (1 to 48) | A cap on Leader requests in 24 hours. |

The Leader records one of these results for each issue: `eligible`, `dependency_blocked`, `human_decision_blocked`, `resource_blocked`, `needs_scope_clarification`, `completed` or `standing`. Builders then do not get work that cannot finish yet. Set the policy with `PUT /api/v1/agent-teams/github-scopes/{scope_id}/coordination-policy` (it needs `expected_version`), or in the Autonomy panel of the Teams page. Most teams leave it off. They add ready labels in the order of their dependencies.

## Dispatch workspaces

Each item that runs at the same time needs its own folder: a dispatch workspace. Two builders in one folder would overwrite each other's files. Each workspace is leased to one item. Nobody else writes there until the item ends.

- When you enable a scope, Synth City creates up to `max_concurrent_dispatched` workspaces, named `dispatch-1`, `dispatch-2` and so on, beside the primary checkout.
- To add one by hand, call `POST /api/v1/agent-teams/github-scopes/{scope_id}/workspaces` with `{"path": "/home/agentuser/work/dispatch-1"}`. The path must be a direct sibling of the primary checkout. The checkout itself is refused.
- With no workspace, the item stays pending (`queued_no_workspace`). The Work page shows the reason, and `GET …/workspaces/readiness` explains it.
- The owner releases the workspace when the item is merged. If an item ends badly, the lease can stay. `POST …/workspaces/{workspace_id}/force-release` frees it. It needs Team Director authority (a Director assigned to the team, or the emergency key) and a JSON body with `force` set to `true`, `expected_leased_at` and a `reason`. It shows the unpushed work that it discards. See the [Agent Teams API](/api/agent-teams#activation-workspace-coordination-and-recovery-routes).

When the controller and the agents run as different operating-system users, you need one `sudoers` rule and a `safe.directory` entry for each checkout. See [Installation](/guide/installation#separate-controller-and-agent-users) and the [Supervised Factory Playbook](/guide/supervised-factory-playbook).

## The supervisor

A [supervisor](/guide/glossary) is optional. It is recommended for teams that run without a person at the keyboard. The Leader is inside the team. It cannot restart a crashed member, upgrade the factory or notice that it is stuck itself. The Supervisor watches from outside. It checks in on a schedule, reads the state of the team and its Mail, and handles incidents. It can be a person or an agent. The steps below set up an external Supervisor. You then decide only what only you can decide: the roster, the models, the budget and the releases. See the [Factory Operating Model](/guide/operating-model).

The factory can also start a Supervisor for you, on the **Supervisor** page. You can [chat with that Supervisor](/features/supervisor-chat) from Slack. An external Supervisor cannot be reached by chat.

1. **Create an external actor.** An admin does this on the factory's computer. Open **Agent Mail → External actors** (`/agent-mail/external-actors`) and select **Register an outside tool**. An administrator can also call `POST /api/v1/external/agent-mail/actors` with an `actor_key`, a `display_name`, a `kind` and the emergency key in `X-Synth-City-Operator-Token`, from the same machine only. Calling it again with the same `actor_key` rotates the token. The factory shows the actor token once. The actor token is a different credential: the Supervisor sends it as a bearer token in later calls. Keep it in a file that only that user can read. You can also list, rotate, revoke and restore external actor tokens on the **External actors** page.
2. **Bind the actor to the team.** Call `PUT /api/v1/agent-teams/presets/{preset_id}/supervisor` with `actor_id` and, if you want, `grace_seconds`. Or use **Edit** in the supervisor section of the team page. One team has one supervisor.
3. **Check in.** The Supervisor calls `POST /api/v1/external/agent-mail/supervisor-checkin` with the `preset_id` and the time of its next check-in (`next_check_at`, at most 24 hours ahead). It gets the supervisor observation back. It reads its Mail with the supervisor inbox.

After `next_check_at` passes, the supervision status is `late`. After the grace period it is `absent`. The default grace period is the larger of 30 minutes and twice the last check-in interval. Nothing restarts anyone for you: the status is a signal. Write the escalation order in every charter: plans to the Leader, incidents to the Supervisor, and decisions about the roster, the models, the budget and the releases to the Director.

## Turn it on

An item goes through these states. The Work page shows each one.

| State | Meaning |
|---|---|
| `pending` | The ready label is on. The issue waits for an eligible builder and a free workspace. |
| `dispatched` | A builder has the item. It plans, the Leader approves, and it builds. |
| `verifying` | The PR is open. Checks run, and a verifier reviews. |
| `ready_for_review` | The PR is ready for the final gates. This state is not proof that a verifier accepted the head, and it does not mean a merge is near. Under Auto policy the backend merges only when the required checks succeeded on the exact head, a verifier accepted that head and no hold label is on. Under Human policy a person merges. Design PRs wait in `awaiting_human_review`. |
| `merged` | The PR is merged. |
| `escalated` | The item stopped and waits for a decision. |

**What escalated means.** Nothing is lost. The branch, the PR and the workspace are kept. The Work page shows the reason. Common reasons: a budget ran out (`approval_rounds_exhausted`, `retry_count_exhausted`), the ready label was removed (`dispatch_label_removed`), the Leader did not answer in time (`leader_ack_timeout`), or the owner went quiet (`owner_idle_timeout`). The usual next steps are a continuation, a retry (only without a PR) or ending the item and filing a follow-up.

Before you turn autonomy on, follow these steps in this order:

1. **Save and launch.** Save the scope disabled. Launch the team, and check that each member is ready. Guided setup keeps saving, launching and activating as separate actions.
2. **Read readiness.** Read `GET /api/v1/agent-teams/github-scopes/{scope_id}/activation-readiness`. It must report no blockers: a bound Leader, one distinct owner for each slot, and a ready Agent Mail session for each member. Read `…/workspaces/readiness` too.
3. **Review the neighbors.** List the other enabled scopes of the team, and the scopes of other teams that watch the same repository with the same ready label. Turning team autonomy on resumes every enabled scope of the team. An overlap does not stop a dispatch, so acknowledge each one on purpose.
4. **Turn team autonomy on.** Call `PATCH /api/v1/agent-teams/presets/{preset_id}` with `{"autonomy_enabled": true}`. It needs an enabled Leader slot.
5. **Enable the scope.** Call `PATCH /api/v1/agent-teams/github-scopes/{scope_id}` with `{"enabled": true}`. Check that `last_polled_at` moves. The watcher polls a scope only when the scope is enabled and the team's autonomy is on.
6. **Start small.** Use low concurrency. Watch the first item from plan to PR, review and merge. Then raise the limit.

## Steer a running campaign

| You want to | Do this | Avoid |
|---|---|---|
| Start an issue | Add the ready label, an area label and a priority label. | — |
| Change the order | Change `priority:N`. | Removing ready labels. |
| Pause everything | Turn team autonomy off. | Killing terminal sessions. |
| Stop now | Create a file that `GITHUB_COORDINATION_HOLD_PATHS` lists, or send Mail with a stop word in the subject. | `pkill` |
| Split a big item | The Leader proposes the parts. You file them and remove the ready label from the original. | Closing an issue whose item is not finished. |
| Upgrade the factory | Follow the upgrade steps in the [Supervised Factory Playbook](/guide/supervised-factory-playbook). | Upgrading with items that are mid-flight. |
| Merge an accepted PR on an escalated item | `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/merge-accepted-delivery` with `expected_head_sha`. | Hand-merging on GitHub. |
| Unstick a merged item | `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/finalize-merged`. Run it first with `dry_run`. | Editing the database. |
| End a stopped item | `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/end-stopped` | — |
| Free a stale workspace | `POST …/github-scopes/{scope_id}/workspaces/{workspace_id}/force-release` | Deleting the folder. |
| Change a model or the roster | Turn autonomy off, edit the slot and relaunch that member. | Changes in the middle of an item. |

The Leader has matching routes for recovery under `/api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/`. See the [Agent Teams API](/api/agent-teams).

There are three ways to stop, from gentle to firm:

| | Autonomy off | Stop Mail | Hold file |
|---|---|---|---|
| New work | Stops. | Not affected. | Stops. |
| Work in progress | The builders keep running in their panes. Synth City stops dispatching, verifying and merging that scope. | The member stops editing until it reads the message. | Dispatch, merge and coordination hold. Running agents are not stopped. |
| Use it when | You want an orderly pause, for an upgrade or the end of the day. | One member must stop now. | The whole factory must stop, even if the UI is down. |

A stop Mail has one of these words in its subject: `stop`, `hold`, `pause`, `halt`, `cancel`, `revoke` or `defer`. It works when the Leader, the bound Supervisor or Synth City sends it. It applies to Claude Code members. The hold file is any path in `GITHUB_COORDINATION_HOLD_PATHS`. See [Agent Mail](/features/agent-mail) and [Server settings](#server-settings).

## A complete example setup

This example shows the values of a small factory. Names, labels and paths are examples.

```yaml
team:
  name: my-project-v1
  backlog_milestone: v1.0
  autonomy_enabled: false        # on at launch
  leader: leader
  slots:
    - {name: leader,    provider: codex-cli,   role: coordinator, effort: high}
    - {name: builder-1, provider: codex-cli,   role: implementer, effort: xhigh, areas: [area-core]}
    - {name: builder-2, provider: claude-code, role: implementer, effort: high,  areas: [area-ui]}
    - {name: verifier-1, provider: codex-cli,  role: verifier,    effort: high}
    - {name: verifier-2, provider: claude-code, role: verifier,   effort: high}
scope:
  repo: example-org/example-repo
  base_ref: origin/release/v1.0
  labels: {ready: my-project-ready, design: my-project-design, hold: my-project-review-hold}
  merge_policy: human            # change to auto when you trust the checks
  max_auto_merges_per_day: 5
  max_concurrent_dispatched: 2
  max_item_effort_minutes: 120
  enabled: false                 # on at launch
  delivery_policy:
    required_checks:
      - {name: Unit tests, app_slug: github-actions}
      - {name: Lint, app_slug: github-actions}
      - {name: End-to-end tests, app_slug: github-actions}
    broad_checks: hosted
    accepted_base_update: merge
    owner_contact: native
  continuation: {enabled: true, revisions: 6, failed_heads: 8, paths: 32, commands: 16}
  workspaces: [dispatch-1, dispatch-2]
supervisor: an external actor, bound with a grace period
```

Then follow [Day one, in order](#day-one-in-order). Read [Supervised Factory Playbook](/guide/supervised-factory-playbook) before you run a campaign.
