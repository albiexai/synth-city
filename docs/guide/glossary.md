# Glossary

The words that the Synth City pages use, in alphabetical order. Each term links to the page that explains it. For the whole picture, read [Start here: how Synth City works](/guide/how-it-works) first.

| Term | Meaning | Learn more |
|---|---|---|
| **Agent Mail** | Synth City's internal messaging system for plans, approvals, handoffs, reviews and questions between team members, the Supervisor and the Director. | [Agent Mail](/features/agent-mail) |
| **Amendment** | Adding files to the work item scope of an approved plan while the item is healthy. The Leader approves it. | [Autonomous GitHub Dispatch](/autonomy) |
| **Approval** | The Leader's decision on a plan. A prose reply is not an approval. | [Agent Mail](/features/agent-mail) |
| **Area label** | A GitHub label on an issue. Among eligible builders whose `area_labels` include it, routing prefers the first free builder without session ambiguity in roster order (or the first matching builder in roster order if all are busy). | [Teams](/features/agent-teams) |
| **Attempt** | One try at an issue, from dispatch to merge or stop. A retry is a new attempt. | [Autonomous GitHub Dispatch](/autonomy) |
| **Backend** | The Synth City server process. It polls GitHub, keeps the database, prepares folders and sends messages. It never writes code. | [Architecture](/guide/architecture) |
| **Builder** | An agent slot that implements issues (typically role `implementer`; routing considers any enabled non-Leader slot whose role is not `coordinator`). It writes the plan and the code. | [Teams](/features/agent-teams) |
| **Campaign** | One stretch of a team's work selected by `milestone:<title>` or `label:<name>` across the team's watched repositories, tracked for its retrospective and delivery metrics. | [Factory audit and metrics](/guide/factory-audit-and-metrics#campaigns) |
| **Capability tier** | A slot's maximum issue difficulty (`low`, `medium` or `high`; unset counts as `high`). Only builders whose tier allows an issue's difficulty label are eligible for routing. | [Configure the factory](/guide/configure-the-factory#slots-one-per-team-member) |
| **Companion paths** | Files (such as tests, fixtures, docs or generated contracts) that travel alongside the files named in an approved plan, governed by the scope's `max_companion_paths` bound. | [Supervised Factory Playbook](/guide/supervised-factory-playbook#companion-paths) |
| **Configuration scope** | Where a Claude Code setting applies: user, project or local. A page can also show a managed or plugin scope. It is not a repository scope. | [Config](/features/config) |
| **Continuation** | A new, bounded revision for an escalated item, on the same branch and PR. | [Autonomous GitHub Dispatch](/autonomy) |
| **Delivery policy** | The rules of a repository scope for delivery: the required checks, base updates and owner contact. | [Repositories](/features/repositories) |
| **Director** | The human authority who decides the roster, models, budget, policies and releases. In API documentation and settings, this same human role is also called the **Operator**. | [Factory Operating Model](/guide/operating-model) |
| **Director key** | The UI name for the **operator token** (`OPERATOR_TOKEN` in `backend/.env`, sent in API calls as `X-Synth-City-Operator-Token`). Stored per browser tab to authorize protected actions. | [Configure the factory](/guide/configure-the-factory#server-settings) |
| **Dispatch** | Giving a ready issue to a builder, with a workspace and a brief. | [Autonomous GitHub Dispatch](/autonomy) |
| **Dispatch label** | The GitHub label that marks an issue as ready. Adding it queues the issue. | [Autonomous GitHub Dispatch](/autonomy) |
| **Dispatch workspace** | A sibling git worktree beside the primary checkout (such as `dispatch-1`), leased exclusively to one running work item at a time. | [Configure the factory](/guide/configure-the-factory#dispatch-workspaces) |
| **Escalated** | Stopped, waiting for a decision. The work is kept. | [Autonomous GitHub Dispatch](/autonomy) |
| **Harness** | A local coding-agent CLI integrated with Synth City (such as Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI 2+, Pi or Muse Code). | [Harnesses](/features/harnesses) |
| **Head** | The latest commit on the branch of a PR. Reviews and checks apply to one exact head. | [Supervised Factory Playbook](/guide/supervised-factory-playbook) |
| **Hold / HOLD** | An emergency stop marker configured in `GITHUB_COORDINATION_HOLD_PATHS` (or a `HOLD`/`STOP` Mail notice) that pauses new dispatch, automatic merge and coordination while keeping running sessions intact. | [Configure the factory](/guide/configure-the-factory#server-settings) |
| **Lease** | The exclusive right of a work item to a workspace folder. | [Work](/features/work) |
| **Leader** | The agent that approves plans, routes reviews and coordinates a team. A team names its Leader slot explicitly. | [Teams](/features/agent-teams) |
| **Member** | The agent in a slot. The slot is the seat, and the member is the agent in it. | [Teams](/features/agent-teams) |
| **Merge policy** | Human policy leaves a PR for a person. Auto policy lets the backend merge an eligible PR after every gate passes. | [Autonomous GitHub Dispatch](/autonomy) |
| **Operator** | The API/settings term for the human **Director** who changes teams, repository scopes, autonomy and recovery. The operator token (**Director key**) marks these changes. | [Autonomous GitHub Dispatch](/autonomy) |
| **Plan** | The list of files, commands and actions that a builder proposes for an attempt. The Leader approves it. | [Supervised Factory Playbook](/guide/supervised-factory-playbook) |
| **Primary checkout** | The existing local clone of the repository that a repository scope names. The backend makes the dispatch workspaces beside it. Dispatched work builds in a dispatch workspace. | [Supervised Factory Playbook](/guide/supervised-factory-playbook) |
| **Queue** | The issues that have the dispatch label and wait for a builder and a workspace. | [Work](/features/work) |
| **Repository scope** | One team's watch on one GitHub repository, with its base branch, dispatch label, primary checkout, dispatch workspaces, required checks and delivery policy. A team has one repository scope for each owner and name of a repository. Use the same spelling every time, because the server keeps the case. A different base branch or label does not make a second scope. Different teams can watch the same repository. | [Repositories](/features/repositories) |
| **Required check** | A CI job named in the delivery policy that must succeed on the exact head before automatic merge. When `required_checks` is configured, non-required check runs do not block merge (legacy GitHub commit statuses still block if failing or pending); when `required_checks` is empty, every check run on the head must succeed. | [Repositories](/features/repositories) |
| **Review** | A verifier's check of one exact head: the acceptance items, the tests and the agreed plan. | [Supervised Factory Playbook](/guide/supervised-factory-playbook) |
| **Review hold** | A GitHub label that blocks automatic merge until the accepting verifier removes it. | [Repositories](/features/repositories) |
| **Routing** | Choosing the builder for an issue. Only enabled builders whose capability tier allows the issue's difficulty are eligible. Among eligible builders whose area labels match, Synth City prefers the first free builder without session ambiguity in roster order (falling back to the first matching builder in roster order if all are busy). | [Teams](/features/agent-teams) |
| **Slot** | One seat in a team: its harness, model, folder, role and charter. The agent in the slot is the member. | [Teams](/features/agent-teams) |
| **Supervisor** | A person or agent outside the team who watches it and handles incidents. | [Teams](/features/agent-teams#supervisor-binding) |
| **Team** | A group of slots with one Leader. It can watch repository scopes. Its slots work for all of its scopes. | [Teams](/features/agent-teams) |
| **Verifier** | An agent that reviews the exact head of a PR. Qualifying roles are configurable per scope (`verifier_roles`, default `verifier`), and neither the item's owner nor the Leader can verify the PR. | [Factory Operating Model](/guide/operating-model) |
| **Watcher** | The backend loop that reads GitHub on a schedule and records the work items. | [Autonomous GitHub Dispatch](/autonomy) |
| **Work item** | The record of one issue in the backend, with its status, owner and workspace. | [Work](/features/work) |
| **Work item scope** | The files, commands and actions that the approved plan lets one work item use. Amendments and continuations change it. It is not a repository scope. | [Autonomous GitHub Dispatch](/autonomy) |
| **Work item scope revision** | One version of the work item scope of an attempt. Revision 0 is the first plan. Continuations are revisions 1, 2 and so on. | [Teams](/features/agent-teams) |
| **Workspace** | Short for **dispatch workspace**: a folder where one work item builds. The backend leases it to one item at a time. | [Work](/features/work) |
