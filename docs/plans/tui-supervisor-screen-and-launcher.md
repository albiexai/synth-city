# TUI Supervisor screen and managed launcher

**Status: plan approved.** The [factory Supervisor approved revision `065fd55`](https://github.com/albiexai/synth-city/pull/1943#issuecomment-7373363536) after the [initial review](https://github.com/albiexai/synth-city/pull/1943#issuecomment-7359365985). The read-only screen can proceed independently: the Supervisor verified that controller v4.4.2 already returns `binding_version` and `team_context_key`. The runner and launcher are approved as a design only; managed launch stays disabled until the release gates pass on a non-production controller. This plan does not authorize dispatch, launch, rebinding, or deployment. The Go client is a separate change in [PR #1919](https://github.com/albiexai/synth-city/pull/1919).

## Goal and ownership

An operator should be able to answer two different questions: **what did our Supervisor last report?** and **can I watch this particular process?** An external Supervisor can report on time without a visible console; a managed process can keep running after its check-in is overdue. Never infer one state from the other.

The controller owns team identity and authorization. On the controller host, a persistent runner service manages a separate systemd unit for each run. A per-run console process in that unit owns the pseudo-terminal (PTY) and its bounded output tail; the API, runner service, and TUI can all disconnect without closing the PTY. V1 excludes tmux, laptop-hosted launches, adopting external processes, automatic restarts, changing bindings from the launcher, and permanent console transcripts.

## PR 1 — Observe the bound Supervisor

- Add `S` on the workboard. Use the selected team, or ask which team when viewing **All teams**. Open the same screen from an overdue Supervisor row in **Needs you**. `Esc` returns to the originating selection.
- **O1 — Check-in age.** Use the existing operator-protected `GET /api/v1/agent-teams/presets/{id}/supervisor`. Pair local timestamps with relative times: “last check-in 7 min ago”, “next check due in 13 min” or “due 5 min ago”. Show the grace period and use the controller’s status for the overdue warning; a passed deadline within grace is not a new controller finding.
- **O2 — Binding identity.** Display the actor and the observation’s `binding_version` together. If the controller does not report a version, show “not reported”; do not invent one for a launch. Label the note **Last report**, not *Currently doing*. Show **No managed console** for external runs; do not imply that the actor is offline.
- Poll only while visible. On failure retain and timestamp the last successful observation. Distinguish no binding, check-in absent, authentication required, and disconnected. Do not fetch a private transcript, register an actor, or perform a check-in on the Supervisor's behalf.
- **Exit criterion:** inspect an existing external Supervisor without tmux; demonstrate healthy, overdue, unbound, and disconnected views. No new backend endpoint or write is required.

## PR 2 — Own a run on the controller host

| Requirement | Implementation contract |
| --- | --- |
| **R1 — Survive restarts** | Do not reuse the Agent Bridge relay’s parent-death signal or startup orphan cleanup. Give each run its own unit, private local console endpoint, PTY owner and bounded in-memory tail. Restarting the broker must not stop that unit. On recovery, reconnect to the existing endpoint and verify both prior output and new output; a surviving PID alone is not success. |
| **R2 — Prove ownership before signaling** | Persist host boot ID, harness PID, kernel process start time, and unit name against the opaque `run_id`. Use a verified pidfd when available; otherwise require all four identifiers to match before signaling. A missing or mismatched identity means **Ownership unknown**: refuse stop, do not release the active reservation on that evidence alone, and do not spawn a replacement. |
| **R3 — Reserve atomically** | Before spawn, use one conditional database insert comparing the team lifetime and current binding version, with a unique partial index for active runs per actor credential across teams. Use a stable credential identifier, never the secret. Store a client-generated request key. Replaying the same key and payload returns the original `run_id`; reusing it for different settings is rejected. A distinct request for an occupied actor returns `409 run_active` with the existing run ID; a stale binding returns `409 binding_changed`. Only the reservation winner may spawn. After an uncertain spawn outcome, reconcile the reserved unit rather than launching again. |
| **R4 — Isolate credentials** | Run the harness under the agent account, separate from the controller account. Build an explicit environment allowlist. Provision only the bound actor’s credential through a run-private file or stdin; keep secrets out of argv, prompts, shared environments, run records, and audit events. Verify the child cannot read controller secrets or another run’s credentials, including via process inspection. Account separation from the controller alone does not isolate runs sharing the agent account: prove that boundary before enabling launch. |
| **R5 — Preserve one Mail identity** | Reconnect the existing run after an API restart; do not register a second live Mail session. Extend managed check-ins to carry `run_id` and verify the actor/run association. Keep existing untagged external check-ins readable. A run ID is a correlation identifier, not a credential. |

Store the served team context keys and binding versions, resolved checkout, harness, requested settings, lifecycle timestamps, and verified native session ID when available. Start an allowlisted executable with structured arguments, never a shell command. Audit lifecycle and authorization events, not console contents.

## PR 3 — Launch, watch, reconnect, resume

| Launch field | Operator contract |
| --- | --- |
| Host, teams and identity | Show the actual execution host, actor, and **all** team contexts it serves, even through a localhost tunnel. Send the reviewed binding version and team context with the request. Launch does not replace a binding. |
| Working directory | Select a configured checkout on that host. Display the resolved path and branch, then revalidate on launch. Tell the Director the checkout is read-only and the private home has no preconfigured harness login; do not promise writable notes or reuse of the controller's login. |
| Harness, model and effort | Start with installed Claude Code and Codex. Reuse controller provider launch contracts. Offer **Harness default**; explicit choices are **requested at launch**, not runtime observations. |
| New or resume | For **New**, preview team context, charter, and check-in expectations. For **Resume**, require the exact verified native session for the host, harness, and checkout. No “latest” fallback and no silent fresh start. |

**L1 — External overlap.** One actor credential represents one Supervisor, even if it serves several teams. If the external actor has checked in recently, refuse launch unless the Director types “I have stopped the external Supervisor for actor X” with the actual actor identifier. Record who acknowledged and when. A missed check-in is not proof of a stop. A subsequent untagged check-in for an actor with a managed run raises a **two Supervisors** finding; it does not kill either process.

**L2 — Resume proof.** These are candidate proofs, not verified harness capabilities. Test them with the pinned versions under the intended account before offering resume:

- **Claude Code:** generate and record a UUID before a new launch and pass it as `--session-id`. Verify that the exact account-owned session record under the harness home’s `projects/<encoded checkout>/` exists for that UUID and records the resolved checkout as its `cwd`. Do not use `--continue`.
- **Codex:** include the non-secret `run_id` in the first prompt of a new run. Bind the native ID only if exactly one newly created session under that account’s Codex home matches the resolved checkout and the nonce in its first user message. Never use `resume --last`. Zero or several candidates disables resume.
- For either harness, require agreement with the recorded host, account, checkout, actor/run and native ID. Reject a different session or incompatible provider configuration; report expired harness login distinctly. Do not silently start fresh. If a pinned version cannot supply trustworthy evidence, leave resume disabled for that harness; reconnect remains available.

**L3 — Console and control.** Open read-only using a short-lived, operator-authorized watch grant bound to the run. Launch, interactive grants/input and stop require Director authority (`require_director_action()` on the write/grant routes); reject Mail-tool requests with `403 director_action_not_via_mail`. Recheck binding before granting control. Allow one writer, make typing explicit, and confirm the exact run and host before Stop. `Ctrl-]` detaches to the Supervisor screen. Controllers without runner support still offer observation.

**L4 — Waiting for input.** Disable the unattended harness’s interactive question tool where supported. Recognize verified prompt signatures in the bounded tail and show **Waiting for input** separately from check-in health. Unknown output is not evidence of a prompt; do not send an automatic answer.

**Reconnect** attaches to the same running process, even without a native provider session ID. **Resume** starts a new process and new `run_id` from a saved provider conversation. If the run is still active, offer Reconnect instead.

## Director decision: observation and reporting only (L5)

The deployed external Supervisor uses operator-only recovery actions as well as Agent Mail. A managed run under the agent account must have **neither direct database access nor the full operator credential**. Inventory its required reads and expose missing observations via read-only API routes. Limit working directories to approved checkout roots under the agent account.

**Option A, decided 2026-12-03:** managed Supervisors may observe and report, but cannot perform recovery writes. The PR 3 launch form must say **Observation and reporting only — no recovery actions** before the Director confirms a launch. Do not present a managed run as a replacement for an external Supervisor responsible for live recoveries. A separate [scoped Supervisor grant design (#1953)](https://github.com/albiexai/synth-city/issues/1953) addresses possible future recovery authority; it grants no permissions here and is not a dependency for the read-only screen.

## Release gates

PR 1 has its own read-only exit criterion above. Before enabling managed launch, demonstrate the following on a **non-production controller**, with normal startup orphan cleanup enabled:

1. Send 20 simultaneous identical launches with one request key: one reservation, unit, process and run ID. Drop the launch response and retry: same run. Two distinct requests for the same actor across teams produce one run and one `409 run_active`. A stale binding returns `409 binding_changed` and starts nothing.
2. Restart FastAPI and then the runner. Verify unchanged harness PID, start time, boot ID, unit and run ID; exactly one live Mail session; and check-ins tagged with the same run ID. Recover the pre-restart tail **and** observe later output from the same PTY.
3. Break the SSH tunnel, close Kitty, reopen, reconnect, resize, and detach. No second process or lost terminal. Stop the run, then resume its verified conversation: **new** run ID.
4. Prove a watch grant cannot type, an expired grant cannot attach, a second writer is refused, and Mail-tool contexts cannot launch, obtain interactive control, or stop. Force PID reuse: Stop refuses and the unrelated process survives.
5. Inspect the harness environment and accessible runner/API process environments using disposable credentials. No operator token, API secret, or other actor credential is readable. Confirm the agent cannot read the controller database.
6. With a recent external check-in, launch fails without typed acknowledgement. After acknowledgement, a later untagged check-in raises the overlap finding. A known interactive prompt raises **Waiting for input** without waiting for a missed check-in; ordinary output does not.
7. Exercise each pinned harness: missing or mismatched session, another checkout or account, ambiguous Codex nonce, changed provider configuration, expired login, missing checkout and unsupported effort. Reject invalid identity or launch options before spawn; a harness-reported login failure must leave no active run and must not trigger a fresh launch.
8. Crash the launcher after reservation but before unit creation. The actor stays reserved on uncertain evidence. Only a Director may release a stranded reservation, after recording independent evidence of no unit start, no associated live Mail session, and the actor's last untagged check-in. A missing collected unit alone is not evidence that it never ran. Refuse ambiguous evidence and non-Director requests; audit who released which run and why. Release never signals a process or launches a replacement.

**Release blockers from review:** R1, R2, R3, L1 and L2. Passing these gates permits consideration of live launch only within the observation-and-reporting scope; it does not grant recovery authority. Failure of a release gate keeps managed launch disabled and does not block the read-only screen.

References: [Supervisor guide](../guide/supervisor-guide.md), [supervised factory playbook](../guide/supervised-factory-playbook.md), [Agent Bridge API](../api/agent-bridge.md).
