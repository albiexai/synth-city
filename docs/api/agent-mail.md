# Agent Mail API

Durable local mailbox coordination in Albiex Synth City for Claude Code, Codex CLI, GitHub Copilot CLI, and trusted same-machine orchestration tools.

## Team And Messages

### List Team

```http
GET /api/v1/agent-mail/team?sync=true
```

Returns Agent Mail participants, grouped by durable member identity. Set `sync=false` to skip the Agent Bridge observation pass.

Each member includes the [shared `agent_status`](agent-teams.md#shared-agent-status).
External member reads and `synth_city_list_team` include this object.
Use it for online, activity, wake, and idle-duration displays.

Legacy `status`, `can_nudge`, `wake_methods`, and `wake_state` remain available.
Delivery receipts retain `delivered_waiting` when the agent must poll Mail.
That receipt does not mean the agent can be woken.
The shared status follows the existing wake target rules and changes no delivery behavior.

### Update Member

```http
PATCH /api/v1/agent-mail/members/{member_id}
```

Updates display name, role, or charter for a durable participant.

### Send Message

```http
POST /api/v1/agent-mail/messages
```

```json
{
  "kind": "context_request",
  "recipient_member_id": 2,
  "subject": "Need API context",
  "body_markdown": "Which service owns this route?",
  "payload": {
    "why_needed": "Another repo agent is implementing a caller.",
    "files_or_symbols": ["backend/app/services/agent_mail_service.py"]
  }
}
```

This route requires the caller's Agent Mail session token. Supported kinds are `message`, `context_request`, `handoff`, and `answer`. Direct messages create receipts for the recipient; a message without a recipient or thread is rejected rather than sent globally.

### Send An Operator-Global Broadcast

```http
POST /api/v1/agent-mail/broadcasts
X-Synth-City-Operator-Token: <operator token>
```

```json
{
  "audience_type": "operator_global",
  "audience_id": "global",
  "subject": "Maintenance notice",
  "body_markdown": "This notice is intentionally for every member."
}
```

Only the operator credential can request this explicit all-member audience. Agent session and external-actor tokens cannot use it.

### List Root Messages

```http
GET /api/v1/agent-mail/messages
```

Returns root messages for the Requests tab and thread browser.

### Get Thread

```http
GET /api/v1/agent-mail/messages/{message_id}/thread?member_id={member_id}
```

Returns a root message and its replies. `member_id` is optional and is used when the UI needs recipient-specific receipt state.

### Mark Read And Acknowledge

```http
POST /api/v1/agent-mail/messages/{message_id}/read
POST /api/v1/agent-mail/messages/{message_id}/ack
```

Both endpoints accept:

```json
{ "member_id": 2 }
```

Acknowledging an answer or handoff closes the relevant request lifecycle state.

### Queue Inbox Check

```http
POST /api/v1/agent-mail/members/{member_id}/queue-inbox-check
```

Requires either that member's authenticated Agent Mail session or an operator token. Normal wakes require unread mail or a pending request; an empty-inbox force wake requires the operator token, `force=true`, and a reason. Delivery targets one currently bound tmux pane or fails closed. Recent redacted attempts are available to operators through `GET /api/v1/agent-mail/wake-attempts`.

### Set Session Wake Participation

```http
PATCH /api/v1/agent-mail/sessions/{session_id}/wake-participation
X-Synth-City-Operator-Token: {operator_token}
```

This operator-only endpoint opts one session in or out of Agent Mail wake attempts:

```json
{
  "wake_enabled": true,
  "reason": "operator_choice"
}
```

`reason` is required and must be a lowercase reason code (3–64 characters; letters, digits, and underscores). Other request fields are rejected. The response contains only `session_id` and `wake_enabled`. This changes wake participation only; it does not reassign a member, team, or slot. Enabling requires a fresh authenticated MCP session bound to exactly one matching observed pane; multiple bindings to one pane are refused. Manually registered sessions are opted out by default, and a change of process, repository, provider, member, or team context clears a prior opt-in.

Wake participation changes are recorded in the operator-only `GET /api/v1/agent-mail/wake-attempts` audit. The audit records the actor type, reason code, target session, and enabled/disabled result without capability tokens or message content.

## Agent-Facing Endpoints

Agents normally call these through the bundled MCP server:

```http
POST /api/v1/agent-mail/agent/register
GET /api/v1/agent-mail/agent/inbox?member_id={member_id}&unread_only=false
POST /api/v1/agent-mail/hooks/session-start
POST /api/v1/agent-mail/hooks/user-prompt-submit
POST /api/v1/agent-mail/hooks/post-tool-use
POST /api/v1/agent-mail/hooks/pre-tool-use
POST /api/v1/agent-mail/hooks/session-end
POST /api/v1/agent-mail/hooks/activity
```

Use the MCP tools from agent sessions instead of calling these directly unless you are debugging the integration.

### Pre-tool-use edit guard

`POST /api/v1/agent-mail/hooks/pre-tool-use` backs the Claude Code edit guard. The managed hook sends `tool_name`, `session_id`, `provider` and `team_slot_id`. The route answers one of three things: `{"guard": "allow"}`, a `hookSpecificOutput` with `permissionDecision: "deny"`, or `{"guard": "unavailable"}`. The hook accepts only those; any other answer is treated as unavailable.

The member is the one whose slot owns the tmux pane that the loopback request came from. That is the same kernel-verified pane binding that registration uses. The route never selects a member from a session key or from the claimed slot alone, because native hooks, MCP registration and this hook name sessions differently. A claimed slot that the pane does not confirm, or a pane with no binding, answers `unavailable`.

- It refuses only `Edit`, `Write`, `MultiEdit`, `NotebookEdit` and Mail tools that change state. `synth_city_check_inbox`, `synth_city_whoami` and the `get_`, `list_`, `render_` and `prepare_` tools are never refused.
- It refuses only while the calling member has an unread message that counts as a stop (see [Edit guard](../features/agent-mail.md#edit-guard-for-unread-stop-and-hold-mail)). Reading the message with `synth_city_check_inbox` lifts the refusal on the next call.
- Like the other native hooks it is unauthenticated, so the refusal reason names only the message id. It never carries the subject or body.
- A non-team event, an unguarded tool, or a slot that has not registered yet answers `allow`. A lookup failure or an unverifiable pane answers `unavailable`.

## Install Endpoints

```http
GET /api/v1/agent-mail/install/status
GET /api/v1/agent-mail/install/snippets
POST /api/v1/agent-mail/install/claude-code/apply
POST /api/v1/agent-mail/install/claude-code/uninstall
POST /api/v1/agent-mail/install/codex/apply
POST /api/v1/agent-mail/install/codex/uninstall
POST /api/v1/agent-mail/install/copilot/apply
POST /api/v1/agent-mail/install/copilot/uninstall
```

Install and uninstall endpoints mutate real user configuration and create best-effort backups before changes.

## External Local Orchestration

Trusted same-machine tools use the external Agent Mail prefix:

```http
POST /api/v1/external/agent-mail/actors
POST /api/v1/external/agent-mail/supervisor-checkin
GET /api/v1/external/agent-mail/supervisor-inbox
GET /api/v1/external/agent-mail/members
POST /api/v1/external/agent-mail/messages
POST /api/v1/external/agent-mail/broadcasts
POST /api/v1/external/agent-mail/context-requests
POST /api/v1/external/agent-mail/handoffs
POST /api/v1/external/agent-mail/threads/{message_id}/replies
GET /api/v1/external/agent-mail/threads/{message_id}
GET /api/v1/external/agent-mail/requests/{message_id}/status
GET /api/v1/external/agent-mail/requests/{message_id}/wait
POST /api/v1/external/agent-mail/requests/{message_id}/ack
```

Operator-key actor registration is loopback-only. With sign-in configured, a verified user session can provision its own tab actor through the same endpoint. The server records the user and current admission from the verified session. Repeating a tab key within one admission rotates the existing credential. A different user or a new admission gets a separate actor and separate threads. External send endpoints require the actor's bearer token.

The external members endpoint returns participants from the teams currently bound to the bearer actor as Supervisor. With sign-in off, an actor that has never been bound as a Supervisor receives the full legacy roster. With sign-in on, or once an actor has been bound, an actor without current team bindings receives an empty list.

Once the factory records an actor's Supervisor binding, the actor can send messages, context requests, handoffs, replies and broadcasts only within its current bound teams. Removing its last binding ends its ability to send Mail. The upgrade records bindings that are active at migration time. Bindings removed earlier fall outside the backfill.

A repository broadcast is refused in full if any recipient is outside those teams. Team-preset and work-item broadcasts check their target team's binding even with an empty roster. A team-scope refusal returns 403 `supervisor_actor_not_bound` with no recipient details. An unresolvable target found while routing one of these sends returns the same refusal.

With sign-in on, a tab actor follows the current authority of its recorded user. An active admin may send to any team. A member may send to teams where the member currently holds a Director assignment. The next send uses the updated role and assignments. A send outside the current scope returns 403 `external_actor_send_forbidden` with no recipient details. Account removal or bootstrap unclaim retires that admission's browser credentials. The earlier bearer tokens stay invalid after readmission or reclaim. A recorded Supervisor binding continues to limit the actor to its bound teams.

The bound Supervisor of a team uses `supervisor-checkin` and `supervisor-inbox`. A check-in has `preset_id`, `next_check_at` (a future time, at most 24 hours ahead) and an optional `note`. It returns the supervisor observation of the team. The inbox returns up to `limit` messages (default 50) for the bound actor, with lease values redacted. Any other actor gets 403 `supervisor_actor_not_bound`. A changed binding returns 409 `supervisor_binding_changed`, and another refused check-in returns 400 with its code. See [Teams](/features/agent-teams) for the binding.

External broadcasts require `audience_type` and `audience_id`. Supported scoped audiences are `team_preset` (preset ID), `repository` (the `repo_id` from the members response), and `work_item` (GitHub work-item ID). For example:

```json
{
  "audience_type": "repository",
  "audience_id": "repo-id-from-members-response",
  "subject": "Repository notice",
  "body_markdown": "For this repository only."
}
```

Receipt recipients are snapshotted when the message is stored. A keyed replay uses those receipts, not current membership. Existing messages retain their historical receipts and have no inferred audience.

## Reroute a pending initial plan

The designated Leader can send a `rejected` decision with `reassign_to_slot_id` through
`synth_city_approve_work_item` or `POST /api/v1/agent-mail/decisions`. Supply the current
approval request ID, dispatch nonce, and reason. Choose a different enabled build slot on
the same team whose capability tier covers the issue's current difficulty.

The decision, next approval round, and audited handoff are recorded together. A busy target
uses the normal handoff queue. The target accepts before taking ownership and submits its
own plan for approval. The current workspace and lease stay with the item. A refusal,
including a lower-tier target, a paused dispatch, a HOLD, or an exhausted approval round,
leaves the request pending and ownership unchanged.

## Check a request before submitting it

`POST /api/v1/agent-mail/preflight-request` (MCP tool `synth_city_preflight_request`) reports every mechanical problem of a plan, work item scope amendment or continuation request. It is read-only: it creates no request, Mail, nudge or audit row. It needs the owner's member session, and only the item's owner may ask (`403 not_item_owner` otherwise).

```json
{
  "kind": "continuation",
  "work_item_id": 193,
  "dispatch_nonce": "...",
  "summary": "Apply the approved bounded fix",
  "phase": "implementation",
  "execution_target": "workspace",
  "allowed_paths": ["src/a.py"],
  "allowed_actions": ["push_pr_head", "request_verification"],
  "allowed_commands": ["pytest -q"],
  "prohibited_actions": [],
  "max_failed_heads": 1,
  "tool_fallbacks": {},
  "estimate_active_minutes": {"low": 20, "high": 40}
}
```

`kind` is `initial_plan` (send `summary` and `plan_metadata`), `scope_amendment` or `continuation`. `lease_token` is optional and is checked, never echoed. The answer is `{"passed": bool, "problems": [...], "warnings": [...]}`. Each entry has a `code`, a `field` and a `message`. All problems are listed at once, so one call replaces a round trip per rejection.

Rules, each with a code the server also uses:

- **Phase and actions:** `continuation_phase_invalid`; an amendment must be implementation (`amendment_diagnostic_restoration_required`); `execution_target_invalid`; unknown actions (`allowed_actions_invalid`); an implementation needs `push_pr_head` and `request_verification` (`implementation_completion_actions_required`); a diagnostic needs `revert_diagnostic_changes` (`diagnostic_revert_required`) and, when hosted-only, no local build command; `install_hosted_ci_tool` and `tool_fallbacks` go together (`hosted_tool_fallback_required`, `tool_fallbacks_invalid`, `hosted_tool_target_required`).
- **Paths:** repo-relative, no `..`, absolute paths, backslashes or globs (`allowed_paths_invalid`, `allowed_paths_required`). An amendment names closed files (`amendment_closed_file_paths_required`). Preflight lists omitted companion paths in `companion_paths_added`. The repository’s `max_companion_paths` setting, which defaults to 32, limits companions separately and returns `continuation_path_limit_exceeded` on overflow. The named-path limit and cumulative added-path cap count named paths. The amendment’s digest-verified trailer records which paths count as companions.
- **Submit schema:** the limits the real submit routes enforce with a 422 are reported as problems too (`request_schema_invalid`, with the field and the constraint, never the value you sent): `max_failed_heads` of at least 1, a summary of at most 12000 characters, a tool-fallback package of at most 200 characters, and the field types. The submit responses are unchanged.
- **Field types:** a value of the wrong type for any field, such as a list or object given as `phase`, `execution_target` or `summary`, is a problem on that field (never a server error), and the other fields are still checked.
- **Independent fields:** each field is judged on its own, so one bad field does not hide another field's problem, including the path and command limits and the companion bound.
- **Action rule:** an implementation needs `push_pr_head` and `request_verification`, as the submit routes have always required; `edit_production` is not required, so a tests-only implementation stays a tests-only grant.
- **Limits:** paths, commands and failed heads per revision, from the repository scope (`continuation_path_limit_exceeded`, `continuation_command_limit_exceeded`, `continuation_failed_head_limit_exceeded`); an empty summary or the reserved companion trailer in a summary.
- **Initial plan:** `plan_metadata.allowed_paths` must be a non-empty list of closed file paths (`plan_allowed_paths_missing`); later amendments read it. Reserved keys are refused.
- **Stale authority:** unread stop, hold or decision Mail for the owner (`unread_authority_mail`, which names only the message id).
- **Amendment and continuation estimates:** an optional `estimate_active_minutes` (a number, or an object with `high` and optionally `low`) is compared with the repository scope's `max_item_effort_minutes` (default 120). An upper bound above it is `estimate_exceeds_window`, and one within 10 minutes produces `estimate_near_window`. An unusable value returns `estimate_invalid`. Preflight never stores the estimate. The one-hour proposal expiry (`github_continuation_proposal_expiry_seconds`) bounds the path from proposal to activation.

Initial plan submission and preflight check the upper end of `plan_metadata.estimate_active_minutes`. Estimates above the item effort ceiling return `effort_estimate_exceeds_ceiling`. An estimate within the ceiling but above `max_plan_estimate_minutes` returns `plan_estimate_exceeds_limit` with a message suggesting a split. An estimate equal to the plan limit is allowed. An accepted estimate sets the item's effort limit. The submit route checks new requests and preserves exact replays of recorded requests.

The audited repository setting `initial_paths_required` defaults to false. Enable it in the repository limits dialog or with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}`. When enabled, a new first-plan approval without a verified file list is refused with `plan_allowed_paths_missing` when the list is absent, or a path or linkage error when the list cannot be verified. Changes appear in the repository settings history.

For an acknowledged first plan with a file list, `pr_opened` and `pr_ready` compare the reported PR head with its merge base. The readiness note names files outside the plan as `initial_paths_out_of_scope` and reports incomplete evidence as `initial_paths_inconclusive`. The note appears alongside CI status, is refreshed for a newly observed head, and clears when an approved amendment takes effect. The final merge gate and any active revision's boundary still govern delivery.

The continuation and amendment submit routes run the same checks and refuse with the same first code and status as before, so a request that passes preflight is not refused for these rules. Rules that need stored state, such as budgets, a pending request or the repository head, are still checked only when you submit.

## Effort limits and extensions

When the Leader approves an initial plan without an estimate, the item's base effort limit takes the ceiling of the repository scope in effect at that decision. The recorded estimate stays empty. Work and its item detail show the base limit as “scope ceiling (no estimate).” Items already approved without a limit retain that state and continue to return `effort_limit_not_set` on extension requests.

The effort monitor sends its usual advisory notice at the limit. A defaulted limit uses all room under an unchanged repository scope ceiling. A ceiling increase can create room for an extension under the usual Leader rules.

When the bound Codex owner reports a usage-limit error, the effort monitor suspends its clock. It records a provider-blocked interval in the attempt's retrospective process time. The interval remains open if a later observation is unavailable. New native turn evidence from the bound owner closes the interval and starts a fresh effort span.

Codex activity is reported as `unknown` with reason `provider_usage_limit` during the block. Automatic wake follow-ups require known idle evidence. Usual wake follow-up rules apply when a later turn completes successfully and supplies that evidence.

Lease-bound owner progress and native contact renewal end all pending observation waits for the item with a `contact_renewed` outcome. An expired wait ends with an `expired` outcome after a new nudge supersedes it or the item leaves the dispatched state. The monitor can still promote a current expired wait once it confirms the observation gap. Only the current unexpired wait and an active operator pause can block a Leader extension on observation grounds. Resuming an active pause requires the operator.

- `POST /api/v1/agent-mail/effort-extensions` takes a Mail session of the item's current Leader. The body has `work_item_id`, `dispatch_nonce`, `minutes` (a whole number, at most the step cap), `expected_extension_minutes` (the extension total the Leader saw), `reason` and `evidence`. The MCP tool is `synth_city_extend_effort_limit`.
- A refusal's `detail` is one code: `effort_extension_stale`, `not_item_leader`, `extension_reason_required`, `extension_evidence_required`, `expected_extension_minutes_required`, `effort_limit_not_set`, `extension_exceeds_cap`, `effort_extension_total_changed`, `extension_exceeds_ceiling`, `effort_extension_not_acknowledged`, `effort_extension_paused` or `effort_extension_no_recent_activity`.
- At approval an estimate over the ceiling is refused with `effort_estimate_exceeds_ceiling`, and an unreadable estimate with `effort_estimate_invalid`.
- The repository scope setting is `max_item_effort_minutes`, changed with `PATCH /api/v1/agent-teams/github-scopes/{scope_id}` (operator token). It accepts 15 to 1440 and defaults to 120.

Repository scope settings control the Leader's extension step. The smaller of `effort_extension_cap_minutes`
and `effort_extension_cap_percent` of the original limit applies, rounded down to whole minutes. Either bound
can be set to zero to disable extensions. The scope ceiling still limits the total. Use
`PATCH /api/v1/agent-teams/github-scopes/{scope_id}` to change a scope setting with the Director key
and `GET /api/v1/agent-teams/github-scopes/{scope_id}/settings` to read its limits and audit history.

## Healthy work item scope amendments and submitted review settlement

These routes use the `/api/v1/agent-teams` prefix and current member session authentication.
The owner requests `POST /github-work-items/{id}/scope-amendments` with the same normalized
proposal fields as a continuation, with `phase: implementation`. The server assigns immutable
`origin_kind: scope_amendment`; ordinary continuations retain their escalation and PR requirements.
The corresponding MCP tool is `synth_city_request_scope_amendment`.

`allowed_paths` is the amendment's whole effective path set: name every approved path you keep as well as the new ones, because completion checks changed files against exactly this list. List each approved path you deliberately drop in the optional `withdrawn_paths`. If approved paths are missing and `withdrawn_paths` doesn't list exactly those, the request is refused before anything is stored: `409 amendment_base_paths_omitted` when nothing is withdrawn, `409 amendment_withdrawn_paths_invalid` otherwise. Companion paths count as named. Existing revisions keep the allowed paths they were approved with.

A healthy amendment works before a PR exists. It reads the assigned branch's committed head
and tree without discarding held edits. Its path baseline must come from structured approved
initial-plan metadata or the preceding approved implementation revision. Legacy plans without
verifiable structured paths are refused; prose does not establish authority. By default, each attempt allows
three approved amendments (`amendment_count_limit`), eight amendment requests of any
outcome (`amendment_request_limit`) and sixteen cumulative normalized unique added file paths
(`amendment_added_path_limit`). Only an amendment the Leader approved counts toward the three, so a
rejected proposal does not spend the owner's correction budget; it does count toward the eight
requests, and its added paths and removed paths do not refund the path limit. Existing stricter
path, command, revision and failed-head limits still apply. The repository's Director can change those
defaults and the companion-path bound in the scope settings. Exact current-round replays consume no
additional unit.

Amendments reuse `synth_city_decide_continuation` and `synth_city_ack_continuation` for the
current Leader decision and separate delivered owner activation. Requesting an amendment stops
existing source authority until that round is approved and acknowledged. The attempt, lease,
held edits and budget history remain bound; no retry, merge or lease release is granted.

After acknowledging an implementation amendment that has no PR, open the first PR and
report `pr_opened` or use `pr_ready` to create the tracked PR. The attempt stays dispatched
until the owner reports `continuation_completed` at the current PR head. That report submits
the amendment for independent review and verification.

If the owner hands off a submitted revision after a current changes-required review, the
accepted handoff supersedes the former owner's authority. With an amendment slot available,
the new owner can request a fresh bounded amendment using the superseded revision's approved
paths as the baseline. The new owner needs a new Leader approval and must acknowledge it before
editing. The previous revision and approval retain their original owner in history.

For a submitted implementation revision, the current Leader first assigns an independent reviewer
for the exact attempt/revision/head through `synth_city_watch_required_checks`. That assignment
identifies the reviewer; CI success alone is never review authority. The assigned reviewer calls
`synth_city_record_revision_review`, or `POST /github-work-items/{id}/revision-reviews`, with
`dispatch_nonce`, `revision`, a full `head_sha`, `summary`, and a GitHub `evidence_url` linking the
source review. The optional `verdict` is `changes_required` (the default) or `accepted`. Reviewer
identity comes from the authenticated session. A superseding disposition retains history; the reviewer may explicitly withdraw through
`synth_city_withdraw_revision_review` / `POST /github-work-items/{id}/revision-reviews/{review_id}/withdraw`.

The current Leader settles an active negative fact through `synth_city_end_submitted_revision`
or `POST /github-work-items/{id}/submitted-revision/end`, supplying `review_id`, `dispatch_nonce`
and `reason`. The server rechecks reviewer assignment, source head, current sessions, owner,
Leader, policy, lease and pause/HOLD fences after external reads. It supersedes the submitted
revision and clears owner acknowledgement. In the usual case, resuming source work requires
a fresh bounded amendment, Leader approval and owner activation.

If the submitted revision is an approved work item scope amendment, settlement escalates the item with
`amendment_budget_exhausted` when the current attempt reaches three approved amendments
(`amendment_count_limit`) or eight amendment requests of any outcome (`amendment_request_limit`).
The item, PR and workspace lease stay bound to the attempt. The owner can use
`synth_city_request_continuation` within the existing continuation budgets. The Leader must approve
the proposal, and the owner must acknowledge the delivered revision before editing. Settlement alone
grants no source, independent acceptance, CI, human review or merge authority.

If a completed implementation revision's exact PR head conflicts with its base at an amendment
limit, the controller can move the same attempt to `integration_update_conflict` when the scope
permits that continuation reason. The owner can request a bounded implementation continuation
within the completed revision's approved paths. It uses the existing continuation budgets and
requires fresh Leader approval, owner acknowledgement, and independent review of the new head.

An independent `accepted` fact for the exact submitted head is settled by the current Leader, who must
differ from the owner, through `synth_city_settle_accepted_revision` or
`POST /github-work-items/{id}/submitted-revision/settle-accepted`, supplying `review_id`,
`dispatch_nonce` and `reason`. The server rereads every required job of the delivery policy for that
head and refuses unless each is successful with GitHub Actions provenance. It also rechecks the open
PR head, reviewer assignment, owner, Leader, lease, nonce and pause/HOLD fences after that read, and
refuses while a negative fact or a pending approval exists. It consumes the fact and marks the revision
completed. The item status, counters, budgets, approval rounds and lease do not change. This action does
not mark the PR ready, merge, lift a pause or HOLD, waive a prohibition, change policy or budgets,
release a lease or approve source.

Operator cancellation also accepts submitted revisions, and exhausted diagnostics after exact
baseline-tree restoration. A restoration commit may have a different SHA. An already charged
failed head still requires restoration; cancelling preserves budget history and the lease.
Closed, unmerged submitted PRs on escalated attempts are superseded by bounded verification;
that observation grants neither retry nor lease release. Cancelled or timed-out check runs remain
visible and inconclusive, consume no product-failure unit, and cannot satisfy required CI.
A real failed check in the same observation still charges the head once.


### Leader-run standard recoveries

The current Leader can use `synth_city_leader_cancel_revision`, `synth_city_leader_finalize_merged`,
`synth_city_leader_release_workspace` and `synth_city_leader_end_stopped`. Their routes are under
`POST /github-work-items/{id}/leader-recovery/`. Each one calls the
operator service, so it keeps every operator guard, and adds these checks: the caller is the current Leader
and differs from the owner, there is no pause or HOLD, and a Supervisor is bound.

- **Cancel** needs the revision number, nonce and a reason, and cancels one active or submitted revision.
- **Finalize merged** first reads fresh merge evidence and a digest (`dry_run`, the default in the tool),
  then records the merge only if the digest still matches. It performs no merge and releases nothing.
- **Release workspace** uses the `workspace_id` and exact `leased_at` from
  `synth_city_get_work_item_context(work_item_id, leader_release=True)`
  (`GET /github-work-items/{id}/leader-recovery/release-workspace/context`). The current Leader
  passes those values as `workspace_id` and `expected_leased_at`. This read leaves the workspace
  lease in place and returns only the work item ID, workspace ID, and UTC lease start.
  Release requires a terminal item and a clean, readable tree. Commits outside the local base must
  match the head, branch and source repository of the recorded PR, including a closed unmerged PR.
- **End stopped work** uses the generation and work item scope revision from `synth_city_list_work_items`. It records
  `deferred` with a target milestone or `superseded` with the delivering merged PR. It releases a verified clean
  lease and clears the stopped item's current attention. See [Maintenance](agent-teams.md#maintenance).

Every request carries an `operation_id`. The same request again is a replay and never repeats the action; a
different request under the same id is refused as `operation_conflict`. The action keeps its existing audit
fact. One notice per action goes to the bound Supervisor, from the Leader's own member identity, with a stable
key. If the action committed but the notice failed, the response is `recovery_notice_failed` (502), the failure
is recorded, and repeating the same request sends only the notice. Policy changes, limit raises, approval,
merge, and dirty or unknown-state releases remain operator-only. These tools grant no other authority.

A refused cancel or finalize that committed nothing frees its `operation_id` for a corrected request. The id is
freed by one statement that also proves no effect committed, and every execution that rests on the id re-checks
inside its own transaction that the id still holds its request, so a refused caller cannot erase a winner's record
or let a conflicting request commit. A HOLD that arrives during these checks stops the action.

A release commits an execution marker on its id before any external effect can start. The id is freed for a
corrected request only when that attempt provably never started the credential revoker, that is, the final
authority check refused it before the first external step. Once the revoker may have run (it failed, its result
is unknown, or the process stopped), the id stays bound to the exact request: a corrected request is refused as
`operation_conflict` and the same request retries. A retry that adopts such a marker inherits its uncertainty, so
a later attempt that is refused before its own revoker still cannot free the id. A plain legacy claim from the
earlier interim is read the same way. The retry is guarded and can fail: if the revoker refuses, the response is
its error (503), the id stays bound, the lease stays, and no success notice is sent. Use a new `operation_id` only
after the operator confirms the earlier attempt's effect.
A release records its outcome on the id's ledger row. A new release claim is `claimed:r2`; the attempt moves it to
`executing:<attempt>` before any external step, and the row becomes `done:<attempt>` in the same transaction that
clears the lease and records the release audit, so a committed release always has its done row. The success notice
is sent only when the row is that attempt's own done row. A replay (an exact repeat that did not run the release)
answers `already_released`, with the one keyed notice, only when the row of its `operation_id` holds the exact
request and is a done row. A plain `claimed` row, which only the earlier interim wrote, may answer the same way
once the release is committed (the historical exception). An executing row, a clean `claimed:r2` row, a missing
row or another request is refused (`recovery_context_changed`) and sends nothing. Limit: the committed release
audit belongs to the lease, so a legacy plain `claimed` row cannot be told apart from a release that another
operation id made; that row is answered as released.

### Continuation phases

A continuation or amendment request names one phase. The Leader's decision prompt and the recovery proposal
prompt use this wording:

> Temporary diagnostic changes (instrumentation, hosted log collection, probe edits) use phase `diagnostic` and must be reverted with `revert_diagnostic_changes`. Any change that stays in the PR, including re-adding tests or code, uses phase `implementation` and includes `push_pr_head` plus `request_verification`.

- **Example, `diagnostic`:** add a temporary log line to a probe script and read the hosted run's output. The PR returns to its approved baseline with `revert_diagnostic_changes` before the attempt can continue.
- **Example, `implementation`:** re-add a test that an earlier revision removed. The test is a permanent change, so the revision allows `push_pr_head` and `request_verification`, and the test stays in the PR.

### Reviewer binding (#999)

`synth_city_get_review_binding`, or `GET /github-work-items/{id}/review-binding`, gives an assigned reviewer `work_item_id`, `pr_number`, `dispatch_nonce` and `active_scope_revision`. A complete comparison for the current first-plan PR adds `initial_path_comparison`, with the compared head and base, changed files inside the work item scope, approved companions, files outside the work item scope, and any outside-scope note. The nonce is private and only belongs in the review tools. The comparison grants no review or merge authority.

The caller comes from the authenticated session (no session: 401 `session_token_required`; a session without a team slot: 403 `session_not_slot_bound`). Exactly two callers are allowed, and every check reads fresh values:

- **The team's current verifier**, by the same rule as a head review: the current member of an enabled slot of this team whose role is `verifier`, not the owner or the Leader.
- **The reviewer named on the item's required-check watch.** The watch must be for the current nonce, the current work item scope revision, the pull request's **exact current head** (read from GitHub, with the checks used when the watch is registered: open, not merged, the item's branch, this repository) and the **current delivery policy**. The reviewer must still be the current member of an enabled slot of the team, and not the owner or the Leader. After the GitHub read, the whole authority is checked again: a healthy context, and the same attempt, revision, pull request, owner, team, Leader, branch, repository and delivery policy. The observed pull request, the watch and the reviewer are checked against those post-read values.

Everyone else gets 403 `current_independent_reviewer_required`.

- **For the named reviewer,** 409 `review_binding_unavailable` means: the item has no pull request, the context isn't healthy, the GitHub read fails, the pull request doesn't match, or the authority or policy changed during the read. There is no fallback to a stored head.
- **For the verifier,** the route uses the head-review authority: the current verifier and the item's fresh attempt. It doesn't require a healthy context and makes no GitHub read. It answers 409 only when the item has no pull request or no attempt nonce. The review tools then enforce their own head and revision rules.

### Reviewer verdict for the exact head and the auto-merge gate

`synth_city_record_head_review`, or `POST /github-work-items/{id}/head-reviews`, records an explicit
`accepted` or `changes_required` verdict for the pull request's exact current head. The verdict is
required and is never inferred from the summary. The request carries the attempt nonce, the 40-character
head, the verdict, a summary and the link to the source review on this pull request. It covers initial
attempts and scoped correction heads alike, and it does not replace the revision-review tools or the
Leader's settlement of a submitted revision.

The recording member comes from the authenticated session. It must be, at that moment, the current
member of an enabled slot of this team whose role is `verifier`, and it must not be the owner or the
Leader. A newer fact for the same head supersedes older ones, and an identical replay returns the
existing fact. A fact grants no source, readiness or merge authority.

With `merge_policy` set to `auto`, a code item merges automatically only when the latest active fact for
the pull request's current head is `accepted` and its reviewer still qualifies when the gate runs. This
check does not depend on a required-check watch. The review hold label still blocks first, and the
gate runs again at the merge boundary. The work view shows the state through the item's status note:
`Waiting for reviewer acceptance at <sha>`, `Head changed since acceptance (accepted at <sha>, head is <sha>)`, `Reviewer requires changes at <sha>` or `Reviewer accepted head <sha>`.

## Remaining-work report context

`synth_city_prepare_work_remaining_summary` reads the current Leader's context from
`GET /github-work-items/{id}/remaining-work-context` and turns it into the three short lines (Remaining, Estimate,
Next) that the owner publishes. Only the current Leader may read it.

- **In-flight item.** The context exists only while a leased workspace's local head equals the published head. It is
  bound to that head.
- **Terminal item.** A merged, completed or closed item has no workspace to observe. Its context is bound to the
  recorded verified head (`last_verified_sha`) instead, so the post-merge summary can still be prepared after the
  workspace is released. Without a valid recorded head, or while the workspace is still leased, or when the item,
  its verified head or its workspace changes while the route reads, the route returns `409
  progress_context_unavailable`. The route checks the terminal facts again against the item before it answers.
- **No authority value.** The context, the published marker and the route response carry no dispatch nonce, lease
  token or other authority value. The marker holds only public references: `work_item_id`, `owner_slot_id`,
  `scope_revision`, `source_sha`, `phase` and a public `generation`. The generation is the full SHA-256 digest of a
  versioned domain string, the work-item id and the dispatch nonce. It names one dispatch, changes with every
  replacement dispatch (a retry reset included, even for the same owner and the same published commit), and is not
  a secret, a MAC or a capability: no endpoint accepts it, and every authority check still compares the raw private
  nonce. The route compares the nonce with the live item and does not return it (`dispatch_nonce` is null in the
  response). A published block that still carries a `dispatch_nonce`, or an old counter-only `attempt`, is treated
  as invalid and is never trusted; the product does not rewrite old blocks, so the operator removes them by hand.
- **Final fence.** After its last awaited Leader check the route reads one joined projection of the item and its
  workspace lease, then compares nonce, owner slot, work item scope revision, generation and the item status the context was
  built under (`remaining_work_context_status`) before it answers; a recorded-head context also needs a terminal
  status, no leased workspace and the same verified head. Nothing awaits after that projection. Any difference
  returns `409 progress_context_unavailable`.
- **No GitHub write.** The tool and the route write nothing to GitHub. The owner publishes the block, or the
  system-owned PR comment shows the generated summary.

### Campaign feature design verdicts

An independent verifier uses `synth_city_list_campaign_design_reviews` to find features whose tracked work has
merged. The list includes the design reference, the integration branch, preview and seed instructions, and
viewport widths. The verifier runs that repository's preview separately. If the repository provides no recipe,
use its own instructions and describe the run in the verdict.

`synth_city_record_campaign_design_verdict` records `matches`, `differs`, or `missing` for the exact integration
commit it reviewed. Attach a stable HTTPS screenshot link for each viewport or an output link for a nonvisual
review. List each difference with its element, severity and a short description. Share only evidence and
descriptions that the campaign can safely publish.

The repository poll creates a linked issue in the same campaign for each unresolved finding. A lost GitHub
response leaves the finding uncertain until the poll can read the original issue. The Director can accept a
specific finding with a reason through `POST /api/v1/agent-teams/campaign-design-findings/{finding_id}/accept`.
An acceptance preserves any existing follow-up link.

### Set issue difficulty during triage

Send `{"difficulty":"low"}` with any one of `low`, `medium`, or `high` to the route
for your authenticated role.

| Role | PUT route |
| --- | --- |
| Current Leader, using the active Mail session | `/api/v1/agent-mail/work-items/{id}/difficulty` |
| Director, using the shared operator credential through a direct access path | `/api/v1/agent-teams/github-work-items/{id}/difficulty` |
| Team's bound Supervisor, using an external actor bearer token | `/api/v1/external/agent-mail/work-items/{id}/difficulty` |

The Leader can use `synth_city_set_issue_difficulty(work_item_id, difficulty)`.
A successful write returns `difficulty`, `source`, and `actor_reference`.
The server derives attribution from the authenticated role. The Leader receives
`difficulty_override_protected` when the current choice is protected. Paused or
held work and items past triage refuse difficulty writes. GitHub App mode uses a
repository-scoped token with Issues write permission. A response of
`difficulty_write_uncertain` means GitHub may have changed the labels and the
Factory could not confirm the result. Read the issue and its recorded provenance
before attempting another write.
