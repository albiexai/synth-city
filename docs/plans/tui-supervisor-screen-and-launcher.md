# TUI Supervisor screen and managed launcher

**Status: proposed for factory Supervisor review.** This is a design review, not authorization to dispatch work, start a Supervisor, change a binding, or deploy a runner. The Go client is proposed in [PR #1919](https://github.com/albiexai/synth-city/pull/1919); keep this plan and its implementation separate from that PR.

## Goal and ownership

An operator should be able to answer two different questions: **what did our Supervisor last report?** and **can I watch this particular process?** An external Supervisor can report on time without a visible console; a managed process can keep running after its check-in is overdue. Never infer one state from the other.

The controller owns team identity and authorization. A persistent Linux runner on the controller host owns the managed process and its pseudo-terminal (PTY). The TUI owns neither: closing Kitty, detaching, or losing an SSH tunnel must not terminate the campaign. No tmux dependency. V1 excludes laptop-hosted launches, adopting external processes, automatic restarts, changing Supervisor bindings from the launcher, and permanent console transcripts.

## PR 1 — Observe the bound Supervisor

- Add `S` on the workboard. Use the selected team, or ask which team when viewing **All teams**. Open the same screen from an overdue Supervisor row in **Needs you**. `Esc` returns to the originating selection.
- Read the existing operator-protected `GET /api/v1/agent-teams/presets/{id}/supervisor`. Show the bound actor, last check-in, next promised check in local time, grace period, and last note. Label the note **Last report**, not *Currently doing*. Show **No managed console** for external runs; do not imply that the actor is offline.
- Poll only while visible. On failure retain and timestamp the last successful observation. Distinguish no binding, check-in absent, authentication required, and disconnected. Do not fetch a private transcript, register an actor, or perform a check-in on the Supervisor's behalf.
- **Exit criterion:** inspect an existing external Supervisor without tmux; demonstrate healthy, overdue, unbound, and disconnected views. No new backend endpoint or write is required.

## PR 2 — Own a run on the controller host

- Provide an opt-in host service under the intended harness account. The API requests launches over a local, access-controlled connection; the runner starts an allowlisted harness with structured arguments, not a shell command. Resolve the configured checkout and executable on the launch host. Refuse an unavailable directory or harness before spawn.
- Persist an opaque `run_id`, host, team context key, Supervisor actor and binding version, directory, harness, requested settings, lifecycle timestamps, and a verified native session ID when available. Reserve the run before spawning. A retry of an identical launch request returns its run; conflicting requests cannot create a second active managed run for the same Supervisor. Revalidate the binding at launch and when granting control.
- Separate authorization to launch, watch, send input, and stop. Provision the bound Supervisor credential separately from the operator credential. Do not inherit the controller environment, put secrets in arguments or prompts, or store them in run records. Keep only a bounded in-memory tail for reconnects. Record lifecycle events, not console contents, in audit history.
- On API restart, reconnect to the runner. On uncertain runner/process identity, report **Ownership unknown** and refuse automatic replacement or signals. A fresh external check-in warrants a warning before launch; a missed one is never evidence that replacement is safe.
- **Exit criterion:** two simultaneous launches and a retry after a lost response leave one process. Restart FastAPI and reconnect to the same `run_id`. Exercise stale binding, runner failure, and PID reuse without signaling an unrelated process.

## PR 3 — Launch, watch, reconnect, resume

| Launch field | Operator contract |
| --- | --- |
| Host, team and identity | Show the actual execution host, even through a localhost tunnel. Show the existing binding; launch does not replace it. |
| Working directory | Select a configured checkout on that host. Display the resolved path and branch, then revalidate on launch. |
| Harness, model and effort | Start with installed Claude Code and Codex. Reuse controller provider launch contracts. Offer **Harness default**; explicit choices are **requested at launch**, not runtime observations. |
| New or resume | For **New**, preview team context, charter, and check-in expectations. For **Resume**, require the exact verified native session for the host, harness, and checkout. No “latest” fallback and no silent fresh start. |

Open the console read-only. Reuse the Agent Bridge pattern of short-lived, purpose-bound terminal grants, addressed to a **run ID**, not a pane. Require an explicit action to type and allow one writer. `Ctrl-]` detaches to the Supervisor screen. **Stop run** confirms the host and exact run. On controllers without runner support, leave observation functional and explain why launch is unavailable.

**Reconnect** attaches to the same running process, even without a native provider session ID. **Resume** starts a new process and new `run_id` from a saved provider conversation. If the run is still active, offer Reconnect instead.

**Release test:** launch on the controller, close Kitty, reopen the TUI, reconnect, resize, and detach. Confirm one harness process throughout. Then stop that run and resume its exact conversation as a new run. Verify invalid session, unsupported effort, missing checkout, expired grant, competing writer, and changed binding are refused without unintended process starts or input.

## Decisions requested from the factory Supervisor

1. Is one active managed run per bound Supervisor the right rule if an actor serves multiple teams? What evidence or operator acknowledgement should permit a launch while an external actor is still checking in?
2. Which host account, approved checkout roots, and actor-credential provisioning mechanism fit the deployed factory? Who may stop a run, and what recovery evidence is required after runner loss?
3. For each initial harness, what evidence ties a native session to a host and checkout strongly enough to allow resume? Where evidence is missing, is disabling resume the right operator experience?

Please reply with **approve**, **approve with changes**, or **revise**, identifying the affected PR and any release-blocking acceptance test. Review does not authorize implementation.

References: [Supervisor guide](../guide/supervisor-guide.md), [supervised factory playbook](../guide/supervised-factory-playbook.md), [Agent Bridge API](../api/agent-bridge.md).
