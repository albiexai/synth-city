# Agent Teams API

Albiex Synth City saved rosters launch or reuse local Claude Code, Codex CLI, GitHub Copilot CLI, OpenCode CLI, Pi, Muse Code, and isolated `oh-my-pi` sessions (`Antigravity CLI` is blocked for factory team slots; `oh-my-pi` is restricted to isolated loopback-stub trials).

*(Campaign lifecycle, finish, freeze, pace summary, Director ask, and campaign design review endpoints mounted under `/api/v1/agent-teams` are documented separately in the [Campaigns API](/api/campaigns).)*

Response timestamps identify UTC with `Z` or `+00:00`. The JSON serializer leaves stored datetimes unchanged.
Send the returned timestamp unchanged in `expected_updated_at` or `expected_leased_at`.
Those two confirmation fields preserve the instant when they decode a UTC or non-UTC offset.
Naive confirmation values keep their existing UTC meaning. Stale instants still fail the existing comparison with 409.

## Authorization

Send the signed-in user session in `X-Synth-City-User-Session`. The table uses **User** for any signed-in factory user, **Admin** for a factory admin, and **Team Director** for a Director of the target team. A valid emergency operator key in `X-Synth-City-Operator-Token` can act as the bootstrap admin across teams. A signed-in admin needs a team assignment for Director actions, with the add-Director exception below.

A current Agent Mail session uses `X-Synth-City-Session-Token`. The preset list and team summary also accept a current team-bound Mail session or a bearer credential for an external actor bound as the team's Supervisor. For either agent credential, the preset list is filtered to the caller's team or teams. The agent must have access to the team named by `preset_id`. Each supplied `scope_id` or `work_item_id` in the summary request must resolve to that same team.

Current Mail sessions sent to a human-only write receive 403 `director_action_not_via_mail`, recorded with `via = mail_tool`. An unknown, closed or stale Mail token on such a write receives 401 `session_token_invalid`, `session_token_closed` or `session_token_stale`. Where an action requires typed confirmation, send the exact action or setting name in `confirm`.

| Route | Access |
| --- | --- |
| GET `/api/v1/agent-teams/presets`, GET `/api/v1/agent-teams/presets/{preset_id}/summary` | User or eligible agent, subject to the team checks above |
| GET `/api/v1/agent-teams/presets/{preset_id}`, GET `/api/v1/agent-teams/presets/{preset_id}/activity`, GET `/api/v1/agent-teams/presets/{preset_id}/directors`, GET `/api/v1/agent-teams/presets/{preset_id}/github-scopes` | User |
| POST `/api/v1/agent-teams/presets/{preset_id}/directors` | Team Director or Admin |
| DELETE `/api/v1/agent-teams/presets/{preset_id}/directors/{user_id}` | Team Director |
| POST `/api/v1/agent-teams/presets`, POST `/api/v1/agent-teams/presets/from-agent-mail`, POST `/api/v1/agent-teams/presets/from-agent-bridge`, POST `/api/v1/agent-teams/presets/{preset_id}/duplicate` | User |
| DELETE `/api/v1/agent-teams/presets/{preset_id}` | Admin |
| PATCH `/api/v1/agent-teams/presets/{preset_id}`, PUT `/api/v1/agent-teams/presets/{preset_id}/leader`, PUT `/api/v1/agent-teams/presets/{preset_id}/supervisor` | Team Director |
| POST `/api/v1/agent-teams/presets/{preset_id}/slots`, PATCH `/api/v1/agent-teams/slots/{slot_id}`, DELETE `/api/v1/agent-teams/slots/{slot_id}`, POST `/api/v1/agent-teams/presets/{preset_id}/slots/reorder` | Team Director |
| POST `/api/v1/agent-teams/presets/{preset_id}/github-scopes`, PATCH `/api/v1/agent-teams/github-scopes/{scope_id}` and PATCH `/api/v1/agent-teams/github-scopes/{scope_id}/continuation-policy` and PATCH `/api/v1/agent-teams/github-scopes/{scope_id}/delivery-policy` | Team Director |
| PATCH `/api/v1/agent-teams/github-work-items/{item_id}/delivery-policy` | Team Director |
| POST `/api/v1/agent-teams/presets/{preset_id}/plan-launch` or POST `/api/v1/agent-teams/presets/{preset_id}/launch/plan` | Team Director or qualifying Mail session |
| POST `/api/v1/agent-teams/presets/{preset_id}/launch` | Team Director |
| POST `/api/v1/agent-teams/github-work-items/{work_item_id}/retry` | Team Director or the qualifying Mail session of the target team's current enabled Leader |
| PUT `/api/v1/agent-teams/presets/{preset_id}/dispatch-pause`, DELETE `/api/v1/agent-teams/github-scopes/{scope_id}` | Team Director |
| PUT `/api/v1/agent-teams/github-work-items/{work_item_id}/difficulty` | Team Director |
| GET `/api/v1/agent-teams/github-scopes/{scope_id}/workspaces/readiness` | Admin or Director of the target team |
| GET `/api/v1/agent-teams/presets/{preset_id}/supervisor`, GET `/api/v1/agent-teams/presets/{preset_id}/work-settings`, GET `/api/v1/agent-teams/github-scopes/{scope_id}/workspaces`, GET `/api/v1/agent-teams/github-scopes/{scope_id}/activation-readiness`, GET `/api/v1/agent-teams/github-recovery-gate`, GET `/api/v1/agent-teams/configuration-observation` | Admin |
| GET `/api/v1/agent-teams/github-scopes/{scope_id}/settings`, GET `/api/v1/agent-teams/github-recovery-gate/active` | User |
| POST `/api/v1/agent-teams/github-work-items/{item_id}/scope-amendments`, `/revision-reviews`, `/revision-reviews/{review_id}/withdraw`, `/head-reviews`, `/submitted-revision/end`, `/submitted-revision/settle-accepted`, `/leader-recovery/{cancel-revision\|finalize-merged/preview\|finalize-merged\|release-workspace\|end-stopped}` | Mail agent (`X-Synth-City-Session-Token`) with slot and role checks |
| GET `/api/v1/agent-teams/github-work-items/{item_id}/review-binding`, GET `.../leader-recovery/release-workspace/context`, GET `.../remaining-work-context` | User or eligible agent |

For planning and retry, a qualifying Mail session comes from MCP and has a connected mailbox. A qualifying Mail session can prepare a launch plan without overrides. Prompt or path overrides, disabled slots, forced respawn, adoption of unbound sessions, and skipping confirmation require the human credential path. Mail requests for those options return 403 `operator_launch_override_required`. Planning returns 403 `authenticated_mcp_session_required` for a Mail session that fails the qualification checks. Retry returns 403 `current_leader_required` when the Mail session fails those checks or lacks the current Leader binding.

See the [v4.5 authority inventory](/api/v4.5-authority#teams-and-factory-coordination) for the full Teams and factory coordination route list.

## Presets

### Shared agent status

The activity route returns `agent_status` for each slot.
Agent Mail members, Live sessions, and factory session associations use the same status service.

| Field | Values or meaning |
| --- | --- |
| `session_state` | `online`, `offline`, or `unknown` |
| `activity_state` | `working`, `idle`, `stopped`, or `unknown` from native evidence |
| `activity_reason` | Native observation reason |
| `wake_state` | `can_wake`, `cannot_wake`, or `unknown` |
| `wake_reason` | Existing delivery refusal code, or null when delivery has a wake target |
| `idle_since` | Native idle event time, or null when that time is unknown |
| `checked_at`, `valid_until` | UTC observation time and expiry; the validity interval is 15 seconds |

Online status and wake status are separate facts.
An old pane observation does not hide a live MCP session.
It can still prevent delivery under the existing wake rules.
For example, an agent can be online and idle, with `cannot_wake` and `wake_target_unbound`.

Calculate idle duration only from `idle_since`.
Do not use mailbox age as idle duration.
Show unknown after `valid_until` expires.
Unknown activity does not prove that work stopped.

The shared status does not grant approval, execution, recovery, lease renewal, or delivery authority.
Delivery checks its current target again.
Legacy native observation fields and wake fields keep their existing meanings.
Shared status reads send no input and change no heartbeat.
They do not save native session identity.
The existing Teams activity route retains its separate first-launch identity capture.

### List Presets

```http
GET /api/v1/agent-teams/presets
```

Returns saved team presets and their slots.

### Get Preset

```http
GET /api/v1/agent-teams/presets/{preset_id}
```

Returns one saved team preset with its slots.

### Create Preset

```http
POST /api/v1/agent-teams/presets
```

```json
{
  "name": "Release validation",
  "description": "Agents used to validate a release branch",
  "slots": [
    {
      "provider": "codex-cli",
      "repo_path": "/home/user/repo",
      "display_name": "Reviewer",
      "role": "planner-reviewer",
      "charter": "Review the plan and implementation against release goals.",
      "ui_color": "purple",
      "controlled_language_enabled": true,
      "enabled": true
    }
  ]
}
```

Slots also accept `"provider": "copilot-cli"` for GitHub Copilot CLI launch/reuse workflows. `ui_color` is optional and must be one of `blue`, `purple`, `green`, `amber`, `red`, `cyan`, or `slate`; send `null` on slot update to clear it.

### Create From Current State

```http
POST /api/v1/agent-teams/presets/from-agent-mail
POST /api/v1/agent-teams/presets/from-agent-bridge
```

`from-agent-mail` snapshots selected durable Agent Mail members. `from-agent-bridge` snapshots currently visible Agent Bridge tmux sessions and can keep multiple same-repo sessions as separate slots.

### Update, Duplicate, And Delete

```http
PATCH /api/v1/agent-teams/presets/{preset_id}
POST /api/v1/agent-teams/presets/{preset_id}/duplicate
DELETE /api/v1/agent-teams/presets/{preset_id}
```

### Team Directors

`GET /api/v1/agent-teams/presets/{preset_id}/directors` returns `created_by_user_id` and a `directors` list. Each assignment has `user_id`, `display_name`, `added_at`, and `added_by_user_id`.

`POST /api/v1/agent-teams/presets/{preset_id}/directors` takes `{"user_id": 42}` and returns the assignment with 201. An admin can add themselves as a Director of any team.

`DELETE /api/v1/agent-teams/presets/{preset_id}/directors/{user_id}` returns 204 on success. Removing the last Director returns 409 `last_team_director`. An acting user without the required directorship receives 403 `not_team_director`.

See [Users and team Directors](/guide/users-and-team-directors) for the role rules and terminal authority.

### Set Leader

```http
PUT /api/v1/agent-teams/presets/{preset_id}/leader
```

```json
{
  "leader_slot_id": 2,
  "expected_leader_slot_id": 1,
  "expected_updated_at": "2026-10-01T12:00:00Z",
  "reason": "Assign the reviewed Leader slot."
}
```

Sets the team's explicit `leader_slot_id`. It uses the Team Director access described in [Authorization](#authorization). `expected_leader_slot_id` (nullable) and `expected_updated_at` must match the current team; `reason` has 1–500 characters. An absent team returns 404 `{"code": "team_not_found"}`. A stale expectation or a guard refusal returns 409 with its `code` and records a rejected audit event; the Leader stays unchanged. Slot order and Role text never select the Leader.

### Supervisor Binding, Dispatch Pause, and Team Work Settings

| Method and path | Access | Behavior |
| --- | --- | --- |
| `GET /api/v1/agent-teams/presets/{preset_id}/supervisor` | Admin | Returns `SupervisorReportObservation` for the team's bound external Supervisor actor |
| `PUT /api/v1/agent-teams/presets/{preset_id}/supervisor` | Team Director | Binds or clears (`actor_id`: positive int or `null`) the team's Supervisor with optional `grace_seconds` (`>= 1`) and optional paired compare-and-set fields `expected_binding_version` + `expected_team_context_key` (`409` on mismatch; `extra="forbid"`) |
| `PUT /api/v1/agent-teams/presets/{preset_id}/dispatch-pause` | Team Director | Pauses or resumes team dispatch (`{"paused": bool, "reason": "..."}`, `reason` 1–500 chars, strict typing, `extra="forbid"`) |
| `GET /api/v1/agent-teams/presets/{preset_id}/work-settings` | Admin | Returns `overrides`, server `defaults`, attributed `history` (`limit` 1–100 default `25`, optional `before_id`), and `next_before_id` for the 7 team-level timing/summary settings |

## Slots

```http
POST /api/v1/agent-teams/presets/{preset_id}/slots
PATCH /api/v1/agent-teams/slots/{slot_id}
DELETE /api/v1/agent-teams/slots/{slot_id}
POST /api/v1/agent-teams/presets/{preset_id}/slots/reorder
```

Slots store provider, repository path, display name, role, charter, UI color, bootstrap prompt, launch mode, provider options, enabled state, `area_labels` and `expertise`. `area_labels` is a list of GitHub label names that route an issue to the slot; the match is exact and case-sensitive. `expertise` is stored but does not route work yet. When no enabled builder has either, any builder without a reviewer role can own an issue, and the item's `routing_method` is `no_area_labels`.

Slots also store `controlled_language_enabled`. The default is `true` for new and existing slots.
Send `false` on creation or slot update to disable ASD-STE100 guidance for that member. Omit the field on update to keep its value.
A copied roster preserves explicit `false` values. This option does not disable the requirement for human review summaries.

The member form exposes the same option. Launch prompts, Agent Mail identity and session-start context, and dispatch instructions use the saved value.
Agent Mail member responses expose `controlled_language_enabled` and `communication_instructions` for team slots. Other participants receive `null`.
The instructions guide agent output. They do not certify ASD-STE100 compliance or change approval and merge authority.

Multiple enabled slots can point at the same repository. Use this for same-repo roles such as planner/reviewer or implementer/reviewer. Each launched slot gets a distinct Agent Mail identity, so external tools should route follow-up Agent Mail requests to the slot member returned by Agent Mail discovery.

## Human Decisions in Backlog Assessments

The current authenticated Leader publishes assessments through `synth_city_report_backlog_assessment`.
For a human decision, use `required_actor: "operator"`.
This rule also applies to incomplete entries with `m1a_acceptance`, `m1b_acceptance`, or `pilot_decision` as the reason.
It also applies to an incomplete entry with an explicit `milestone_acceptance` or `pilot_decision` action.
The assessment route rejects a conflicting actor with HTTP 422 and `operator_gate_actor_required`.
It retains the previous assessment. The rejected report does not advance its revision or notification counters.

Before requesting human input, include the action and its current readiness:

```json
{
  "issue_number": 9,
  "disposition": "human_decision_blocked",
  "reason": "m1b_acceptance",
  "required_actor": "operator",
  "evidence_issue_numbers": [8, 9],
  "human_actions": [
    {
      "kind": "milestone_acceptance",
      "readiness": "requested",
      "prerequisite_issue_numbers": []
    }
  ]
}
```

Use `requested` when the human can act now. Use `waiting_for_prerequisites` when required evidence is absent.
The complete report must still cover every assigned issue. Use the fresh private token only in the authenticated tool exchange.

```http
GET /api/v1/agent-teams/presets/{preset_id}/human-actions
```

This observation also shows human gates from older assessments with a conflicting actor.
It marks their readiness as waiting and sets `coverage_complete` to `false`.
The Leader must correct the report. The observation does not approve work or satisfy a milestone.

## Current Operator Action Records

A current action needs instructions in the main issue body. A comment or Mail message alone is insufficient.
Each record states its status, responsible person, reason, exact action, evidence, completion condition, and UTC update time.
A PR record also states the actual target branch and full reviewed head.
The responsible role must be `operator`. Name any delegated maintainer after the role, such as `operator — Root`.

The Leader can prepare records before a first assessment:

```http
POST /api/v1/agent-teams/github-scopes/{scope_id}/operator-action-contexts/prepare
```

The body is `{ "entries": [...] }`. Use the assessment entry schema for the intended assigned issues.
The current authenticated Leader can prepare one to sixteen unique actions and at most eight PRs.
This route checks repository scope, role, current inspection state, and PR identity. It returns text templates and section markers.
It does not publish to GitHub or grant workflow authority. OFF and HOLD prevent this preparation.

Use `synth_city_prepare_operator_action_contexts(scope_id, entries)` for intended Leader requests.
Use `synth_city_get_operator_action_contexts(preset_id)` for automatic dispatch review and recovery requests.
The latter reads `human-actions?include_templates=true`. Ordinary UI reads omit templates to keep responses small.

### Parent issue and team summary

`parent_issue_url` is nullable. Create and update requests accept an HTTPS GitHub issue URL.
Omit the field to keep its value. Send `null` in a PATCH request to clear it.
The additive startup migration preserves existing teams and links.
The existing `description` supplies the outcome. Completion conditions stay in the parent issue.

`GET /api/v1/agent-teams/presets/{preset_id}/summary` returns one observation for the team card.
It returns the outcome, parent link, existing attention signals, human actions, remaining effort, and next actors.
The `description` field supplies the outcome text. No `outcome` or `done_when` field is added.
`supervisor` stays `"none"` for legacy wire compatibility; bound Supervisor telemetry is returned in `supervisor_observation`.
`hold_code` uses the existing HOLD and recovery-only check.
Attention uses existing recovery actions, recorded owner escalations, and recorded observation pauses.
This read creates no monitor, dispatch action, approval, resume authority, or owner contact.
The existing progress service can refresh its derived observation cache.

The summary limits observations to eight seconds and 64 unfinished tracked items.
The existing human-actions read also limits coverage to 32 repository scopes.
It excludes `merged`, `completed` and `cancelled` items from effort totals.
The total is known only when every included report is current and has validated numeric bounds.
Incomplete, stale, unknown, expired, or changed-context observations keep the whole estimate Unknown.
The total excludes waiting time. Its confidence is the lowest reported confidence.
An empty complete observation has zero remaining effort.
`next_actors` preserves all observed actors. `next_actor_coverage_complete` states whether coverage is complete.
Consumers must check `valid_until` and coverage. These observations grant no execution authority.

MCP tools: `synth_city_get_team_summary` reads the summary.
For a PR's final hold check, pass its tracked `work_item_id` to that tool or to the summary route.
The response keeps attention and human actions for that item and signals with no work-item binding.
It uses the same team coverage, freshness deadline, HOLD and native waiting evidence as the unfiltered read.
The selected item must belong to the preset. This selector is separate from the repository and harness filters.
`synth_city_update_team_parent_issue` changes only the link. Its required nullable argument clears the link with `null`.
`synth_city_create_team` accepts `parent_issue_url`. Existing preset reads return the link.

### Work remaining reports

`GET /api/v1/agent-teams/github-work-items/{item_id}/progress` includes `remaining_work`.
Current validated reports expose `effort_low_minutes`, `effort_high_minutes`, and `confidence`.
Historical reports do not expose current numeric bounds.
The view contains three short fields: `remaining`, `estimate`, and `next_action`.
It includes report state, author, time, source SHA, and optional completed work and assumptions.
The ordinary progress read makes no GitHub writes and changes no dispatch authority.
The progress read is not authenticated, so it names a dispatch by `dispatch_generation`, a public one-way digest of the
work-item id and the dispatch nonce, and never returns the nonce: `dispatch_nonce` is `null`. The same holds for the
preset work-item list. The authenticated routes (work item scope revisions, approval requests, workspaces) keep the nonce that
operator actions need, and add the same `dispatch_generation`. The generation is a public reference, not a secret,
and no endpoint accepts it as a capability. Limit: the dispatch branch name still embeds the nonce and is public on
GitHub; that exposure is tracked separately from this field.

The current Leader uses `synth_city_prepare_work_remaining_summary` to prepare a report.
The tool reads `/api/v1/agent-teams/github-work-items/{item_id}/remaining-work-context` with its Agent Mail capability.
That route requires the current Leader for this item's repository scope. It checks the Leader again after asynchronous observations.
An unavailable published source returns `progress_context_unavailable`. It does not create a report for an unconfirmed checkpoint.
A merged, completed or closed item has no workspace to observe; its context rests on the recorded verified head, is read
once more after the last Leader check, and the response carries no nonce.

Tool inputs are `work_item_id`, `remaining`, and `next_action`.
For a time estimate, supply ordered `effort_low_minutes` and `effort_high_minutes`, `confidence`, and `effort_scope`.
Use `low`, `medium`, or `high` confidence. Omit both bounds for **Unknown**.
Optional `completed` and `assumptions` fields belong in report details.
Text fields are bounded plain text. Private values, markup, raw logs, and completion percentages are invalid.

Publish the exact returned block in the main issue through existing authorized GitHub access.
Copy it to the PR when requesting review. Replace only that block and keep other facts.
The read path accepts one marked, validated block from the exact expected GitHub issue endpoint.
It caches only the sanitized report, not the issue body.

The report must match item, dispatch, owner, work item scope revision, source SHA, and phase.
It becomes historical after a mismatch or two hours. A missing, invalid, or unavailable report has no current estimate.
The UI shows an explicit **Unknown** and retains the authoritative next action.
Reports remain advisory. They do not grant execution, recovery, approval, review, merge, or milestone authority.

### Publication sequence

1. Prepare the intended records. Keep the generated metadata, headings, and labels.
2. Fill every `WRITE_` placeholder. State the exact operator steps and the condition that clears each request.
3. Put one marked section within the first 4096 characters of the main issue body. Use the exact heading `Current operator actions`.
4. Use existing authorized GitHub access. Preserve other issue facts, human edits, and records that belong to other repository scopes.
5. Read the current issue again before updating it. Reconcile concurrent edits. Confirm the published section after the update.
6. Read fresh backlog coordination after publication. Pass its private token to the complete assessment.
7. Update the section when the actor, evidence, PR head, checkpoint, or requested action changes.
8. Set old records to `Cleared` or `Superseded`, or remove them, before reporting that their requests ended.

The returned markers enclose this shape. Fill the generated records; do not publish the example placeholders:

```markdown
<!-- deck:operator-actions:start -->
## Current operator actions

<!-- deck:operator-action:GENERATED_PUBLIC_ID:start -->
<!-- deck:operator-record scope=1 source=leader -->
### Record milestone acceptance

**Status:** Requested
**Responsible:** operator — Juan
**Reason:** The candidate has a recorded evidence packet. Its limits remain explicit.
**Action:** Review the linked packet. Record acceptance or the changes that you require on this issue.
**Done when:** The operator decision is recorded and the Leader updates the gate.
**Updated:** CURRENT_UTC_TIMESTAMP
**Evidence:** https://github.com/OWNER/REPO/issues/NUMBER

<!-- deck:operator-action:end -->
<!-- deck:operator-actions:end -->
```

Use `Waiting for prerequisites` for a future decision gate. Its record must describe the remaining evidence.
Records must remain visible Markdown prose. Do not put them in a code fence, HTML comment, or raw HTML container.
Synth City rejects raw HTML tags before or inside the section. Put the section before existing HTML content.
Keep at most sixteen records in the section. Do not alter a generated public ID or use a private nonce as an ID.

### Validation and incomplete records

All declared human actions need a current matching record before the new assessment is accepted.
HTTP 422 `human_action_context_required` retains the previous assessment when instructions are absent, stale, or mismatched.
`human_action_context_not_cleared` means that the issue still requests a superseded action from this repository scope.
`human_action_actor_required` rejects a declared human action assigned to an agent.
`human_action_completed` rejects an action on a completed disposition.
`human_action_attempt_changed` means an inspection no longer matches the current stopped attempt or checkpoint.

Older assessments and automatic dispatch requests remain visible. Missing or stale instructions produce `state: "context_pending"`.
The UI shows **Action details pending** and names the Leader as the person who must prepare the details.
It keeps Autonomy inspection available. It does not label an unexplained request ready for the human.
This state makes `coverage_complete` false. It never clears a real gate or approves a recovery action.

The observation reports `context_request_id`, `instructions_url`, `instructions_state`, and instruction timestamps.
Records expire after 24 hours. Issue observations expire within 60 seconds. Failed reads retry after a short cache interval.
The observer bounds concurrent issue reads to 32 and PR reads to eight. It stores structural checks, not issue prose or private diagnostics.
Publication failures, read-only credentials, or rate limits leave details pending. No HTTP GET writes to GitHub or sends publication Mail.
Escalation broadcasts and team communication guidance give the Leader the explicit publication task.

The public ID uses only public request identity. Issue prose remains advisory and cannot grant API authority.
No token, lease, private nonce, prompt, raw private log, or private host path belongs in a record.
The parser checks structure and request identity. It does not certify the quality of an agent's explanation.

Existing MCP server processes must reload to expose the new preparation tools. This does not require changing the roster or model.

## Launch Planning

### Plan Launch

```http
POST /api/v1/agent-teams/presets/{preset_id}/plan-launch
POST /api/v1/agent-teams/presets/{preset_id}/launch/plan
```

*(Note: `/launch/plan` is a compatibility alias hidden from the OpenAPI schema with identical behavior and authorization to `/plan-launch`.)*

```json
{
  "requested_by": "OpenClaw"
}
```

The plan checks provider availability, Agent Mail MCP/hooks readiness, reusable Agent Bridge sessions, disabled slots, launch-option validity, and unsafe launch combinations.

For Codex CLI slots, `resume` with `use_last: true` is blocked when multiple enabled slots target the same repository and would need to spawn. Use `plain` for fresh agents, or provide a distinct `session_id` per slot.

### Launch

```http
POST /api/v1/agent-teams/presets/{preset_id}/launch
```

```json
{
  "requested_by": "OpenClaw",
  "confirm_plan_hash": "returned-plan-hash"
}
```

Use `confirm_plan_hash` after reviewing a plan. A Director can pass `skip_plan_confirmation: true` for an intentional one-step launch. A current Mail session receives 403 `director_action_not_via_mail` on this route. Stale plans return 409 `plan_conflict` with the updated plan.

After launch, agents register through Agent Mail and receive team-slot role and charter context.

A launch that starts sessions answers after a few seconds. A session that has already ended by then is `failed` with `block_code: session_ended_at_start` and a fixed reason, and the slot shows that reason as `last_start_notice` until its next launch. A first start that ended does not change the slot to `resume`. A resume that ended keeps the slot in `resume`; to start fresh, set its launch mode to `plain`. A session that ends later is not reported this way.

## Operator delivery policy and maintenance routes

Updating delivery policy requires a Director of the target team, and reading delivery policy history requires a factory admin. The emergency key also works on those routes. See the [v4.5 authority inventory](/api/v4.5-authority#teams-and-factory-coordination) for the other maintenance routes. IDs in paths are placeholders. They grant no authority beyond each route's own checks and do not restart work, acknowledge Mail, reset budgets, merge or accept a milestone.

### Delivery policy

| Route | Behavior |
| --- | --- |
| PATCH `/api/v1/agent-teams/github-scopes/{scope_id}/delivery-policy` | Changes the repository scope's default delivery policy. The body has `expected_revision`, `policy` and `reason`. A changed revision returns 409 `delivery_policy_revision_changed`. New dispatch attempts record the new defaults. |
| PATCH `/api/v1/agent-teams/github-work-items/{item_id}/delivery-policy` | Applies the current repository scope policy to one existing attempt. The body has `expected_dispatch_nonce`, `expected_scope_revision`, `expected_policy_revision`, `target_policy_revision` and `reason`. A changed context returns 409 `attempt_delivery_policy_context_changed`. |
| GET `/api/v1/agent-teams/github-scopes/{scope_id}/delivery-policy/history` | Lists the latest 100 policy change events for the scope. The history is append-only. |

### Delivery policy fields and attempt snapshots

`policy` takes the fields below. Unknown fields are rejected, and every field has a default. The policy is data: it grants no approval, merge, work item scope or execution authority.

| Field | Values (default) | Effect |
| --- | --- | --- |
| `required_checks` | Up to 32 `{name, app_slug}` entries; `app_slug` defaults to `github-actions` (`[]`) | Names the hosted checks a candidate commit must pass. Each identity must be unique. |
| `owner_contact` | `reports` or `native` (`reports`) | `native` lets fresh, bound native work renew owner contact. |
| `owner_idle_seconds` | 60 to 86400, or unset | Owner idle timeout. Unset uses the server setting. |
| `owner_nudge_grace_seconds` | 30 to 3600, or unset | Nudge grace period. Unset uses the server setting. |
| `owner_observation_wait_seconds` | 30 to 1800, or unset; requires `native` | Bounded wait for unknown native evidence, after the usual nudge. |
| `owner_observation_resume_seconds` | 60 to 3600 (`900`) | Resume deadline for a recorded observation pause. Only the operator can resume it. |
| `accepted_base_update` | `disabled`, `fast_forward` or `merge` (`disabled`) | Allows an accepted-base integration update in that mode. `disabled` refuses it. The accepted pull must also carry every required check, from the named app. |
| `broad_checks` | `local` or `hosted` (`local`); `hosted` requires `required_checks` | `hosted` makes the required hosted broad checks the final evidence. |
| `checkpoint_delay_report_seconds` | 60 to 86400, or unset (`1800`) | Owner instruction to report a checkpoint publication delay after this many seconds. |
| `caller_inventory_required` | boolean (`false`) | Owner instruction to record and review the caller inventory before shared-consumer edits. |
| `regression_proof_required` | boolean (`false`) | Owner instruction to show each regression fail on its defective source and pass on the candidate. |

The API rejects duplicate check identities, hosted broad checks without `required_checks`, and an observation wait unless `owner_contact` is `native`.

Attempt snapshots follow these rules:

- A new dispatch copies the scope's current policy and revision into the attempt. Later scope changes do not alter that attempt.
- An attempt created before the upgrade has no stored policy. It keeps the legacy rules until it is adopted.
- The scope PATCH applies only when `expected_revision` is current. A success records a history event and increments the revision.
- The attempt PATCH copies the scope's current policy into the attempt. It runs only while the attempt is `pending`, `dispatched` or `escalated`, its nonce, work item scope revision and policy revision match the request, and the scope is still at `target_policy_revision`. Any other state returns 409 `attempt_delivery_policy_context_changed`.
- History returns up to 100 events for the scope, newest first. Attempt adoptions appear with `work_item_id` set.

### Maintenance

`POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/end-stopped` ends an escalated or failed item.
Send `operation_id`, `expected_dispatch_generation`, `expected_scope_revision`, `outcome` and `reason`.
Read the generation and revision from the item list. Send a null generation when the item has no generation.
For `deferred`, supply `target_milestone`. For `superseded`, supply `superseding_pr_number` for the delivering PR
in the same repository and target branch. The route verifies the PR merge.

The current Leader can use `synth_city_leader_end_stopped` with the same fields and the tracked `work_item_id`.
The service records the reason and destination in the audit, releases any verified clean lease and retires the item's
current attention. The item's dispatch state becomes `cancelled`. A dirty or unpublished workspace, a changed attempt,
or a hold refuses the action. An identical operation can be replayed with the same ID. GitHub issues and milestones
remain under their existing repository workflows.

| Route | Behavior |
| --- | --- |
| `GET /api/v1/agent-teams/presets/{preset_id}/terminal-revisions` | Lists bounded inconsistent non-terminal revisions on terminal work items (`revisions` with `context_sha256` and `proposed_status`, plus `truncated` and `updated_at`) without exposing nonces or leases. |
| `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/terminal-revisions/{revision_id}/reconcile` | Reconciles one inspected terminal revision (`operation_id`, 64-char lowercase `expected_context_sha256`, `reason` 1–240 chars; `409 terminal_revision_replay_conflict` or `terminal_revision_context_changed`). |
| `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/merge-accepted-delivery` | Merges an independently accepted delivery bound to `expected_head_sha` (40-char lowercase hex, `extra="forbid"`, 45s timeout; `409 accepted_delivery_evidence_unavailable` or `accepted_delivery_context_changed`). |
| POST `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/accepted-source-imports` | Records one accepted-source import for the item. Inconclusive evidence returns 409 `source_import_evidence_inconclusive`; a changed context returns 409 `source_import_context_changed`; another refusal returns 409 with its reason. The original owner, work item scope, baseline and budgets remain. |
| GET `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/accepted-source-imports` | Lists at most 64 recorded imports, with `truncated` when more exist. |
| GET `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/observation-pauses` | Lists the latest 20 recorded owner observation pauses. |
| POST `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/resume-observation` | Resumes one unchanged recorded pause. The body has `pause_id` and `reason`. It does not restart work, acknowledge Mail, retry or reset a budget. |
| POST `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/integration-outcome` | Records one idempotent integration outcome (`completed` or `needs_coordination`) for the expected dispatch nonce, work item scope revision and owner slot. `needs_coordination` escalates the item. A replay with different content returns 409 `maintenance_replay_conflict`; a changed context returns 409 `maintenance_context_changed`. |

Responses from the maintenance routes use `Cache-Control: no-store`. An item outside the named team returns 404.

### Amendment and safety-bound settings

The Director can update these six `safety_bounds` fields on `PATCH /api/v1/agent-teams/github-scopes/{scope_id}`:

| Field | Default | Range / Values |
| --- | ---: | --- |
| `max_scope_amendments` | 3 | 0–32 |
| `max_scope_amendment_requests` | 8 | 0–128 |
| `max_amendment_added_paths` | 16 | 0–256 |
| `max_companion_paths` | 32 | 0–128 |
| `continuation_allowed_reasons` | `null` (all default continuable escalations) | Nullable list of allowed continuation escalation reason codes |
| `verifier_roles` | `null` (default head verifier roles) | Nullable list of eligible verifier slot roles |

Widening any of these six bounds (increasing a numeric limit, adding a continuation reason or verifier role, or resetting a restricted list back to `null`) requires `"confirm": "safety_bounds"`. The API returns `400` with `director_confirmation_required` and the proposed `increases` when the confirmation phrase is missing or incorrect. Narrowing or decreasing a bound saves with Director authentication alone. `GET /api/v1/agent-teams/github-scopes/{scope_id}/settings` returns the ranges and attributed history.

## Healthy work item scope amendments and submitted review settlement

All routes below live under `/api/v1/agent-teams` and authenticate with the caller's Agent Mail session token (`X-Synth-City-Session-Token`).

| Method and path | Caller | Purpose |
| --- | --- | --- |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/scope-amendments` | Current owner | Request a bounded healthy scope amendment (`origin_kind: scope_amendment`) |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/revision-reviews` | Assigned independent reviewer | Record a `changes_required` or `accepted` review for a submitted revision |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/revision-reviews/{review_id}/withdraw` | Recording reviewer | Withdraw a previously recorded revision review |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/submitted-revision/end` | Current Leader | Settle an active negative revision review and supersede the submitted revision |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/submitted-revision/settle-accepted` | Current Leader (non-owner) | Settle an independent `accepted` revision review after rereading required checks |
| `GET /api/v1/agent-teams/github-work-items/{item_id}/review-binding` | Current verifier or named watch reviewer | Read `work_item_id`, `pr_number`, `dispatch_nonce`, `active_scope_revision`, `review_link_prefix`, and optional `initial_path_comparison` |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/head-reviews` | Current verifier (non-owner, non-Leader) | Record an exact-head `accepted` or `changes_required` verdict for the auto-merge gate |
| `GET /api/v1/agent-teams/github-work-items/{item_id}/remaining-work-context` | Current Leader | Read bounded remaining-work report context without exposing `dispatch_nonce` |

The owner requests `POST /api/v1/agent-teams/github-work-items/{item_id}/scope-amendments` with the same normalized proposal fields as a continuation, with `phase: implementation`. The server assigns immutable `origin_kind: scope_amendment`; ordinary continuations retain their escalation and PR requirements. The corresponding MCP tool is `synth_city_request_scope_amendment`.

`allowed_paths` is the amendment's whole effective path set: name every approved path you keep as well as the new ones, because completion checks changed files against exactly this list. List each approved path you deliberately drop in the optional `withdrawn_paths`. If approved paths are missing and `withdrawn_paths` does not list exactly those, the request is refused before anything is stored: `409 amendment_base_paths_omitted` when nothing is withdrawn, `409 amendment_withdrawn_paths_invalid` otherwise. Companion paths count as named. Existing revisions keep the allowed paths they were approved with.

A healthy amendment works before a PR exists. It reads the assigned branch's committed head and tree without discarding held edits. Its path baseline must come from structured approved initial-plan metadata or the preceding approved implementation revision. Legacy plans without verifiable structured paths are refused; prose does not establish authority. By default, each attempt allows three approved amendments (`max_scope_amendments`), eight amendment requests of any outcome (`max_scope_amendment_requests`), and sixteen cumulative normalized unique added file paths (`max_amendment_added_paths`). Only an amendment the Leader approved counts toward the three, so a rejected proposal does not spend the owner's correction budget; it does count toward the eight requests, and its added paths and removed paths do not refund the path limit. Existing stricter path, command, revision and failed-head limits still apply. The repository's Director can change those defaults and the companion-path bound in the scope settings. Exact current-round replays consume no additional unit.

Amendments reuse `synth_city_decide_continuation` and `synth_city_ack_continuation` for the current Leader decision and separate delivered owner activation. Requesting an amendment stops existing source authority until that round is approved and acknowledged, or until the amendment ends without an acknowledgement and the earlier approval is proven again (see below). A request that is refused at once, for example for its number of paths, changes nothing. The attempt, lease, held edits and budget history remain bound; no retry, merge or lease release is granted.

While an amendment stops the item, `status_note` says what it waits for: the Leader's decision, the owner's acknowledgement, or a new approved revision after a rejection. A rejected amendment does not hold later work.

When the Leader rejects an amendment, the owner withdraws it or it expires before the acknowledgement, the item gets its earlier acknowledgement back. This applies to the first plan and to an active or completed later revision. The owner, Leader, dispatch, workspace lease, revision and the linked approval must all still fit. Immediately before the merge, one last database query checks this whole proof again, together with the acceptance of the exact head and the `auto` merge policy. The draft state, the hold label and the required checks apply as always. If one part does not fit, the item stays stopped and `status_note` names it. Each controller pass ends an expired amendment. It also checks a withdrawn or expired one again, so an amendment that ended during a HOLD, a pause, an open handoff or while the team was switched off is restored after that stop. An amendment that was requested before the upgrade to v4.8 on a later revision has no saved acknowledgement, so it is not restored. A pull request that a person merges while the item is stopped on a later revision is recorded as merged when its head was submitted or accepted; any other head escalates the item.

A proposal, an approved revision that waits for its acknowledgement, and a queued handoff get the time added in which the factory was away: the computer was off or slept, or the controller did not run for two minutes or more. `expires_at` and `handoff_expires_at` show the new end. What had ended before stays ended, and in doubt no time is added. Until the factory has stored the time away, a request about something past its end gets `503 database_busy` with `Retry-After`, and nothing changes: try again. The limit for a silent workspace lease does not count this time either. The end of a push credential does not move. A deadline set with its full lifetime in the up to 30 seconds between the last check and sleep gets no extra time.

During a critical host hold, retries and prepared resumes can queue, handoffs can queue, and continuation proposals and decisions can be recorded. New assignment briefs, handoff promotion or acceptance, approved continuation delivery and owner activation wait. The time of a proven hold on a running controller is added to live proposal, approved-continuation and queued-handoff end times, with no restarted lifetime. A hold and time away are credited at most once. An uncertain interval gets no credit. Running work, reviews, merges and cleanup continue. When a hold refuses an acceptance, the answer is `409` and the handoff goes back to the queue with a new 30-minute lifetime. After the hold it is offered again with a new message, so the target does not need to repeat its request.

Changes of the wall clock have known limits. In each case an end time gets at most the measured time away. (a) The clock goes forward shortly before a sleep and back at the wake: an end time that ended just before the sleep can get the time. (b) The time away cannot be stored until the controller ends, and the clock went back by more than the sleep: an end time that was set after the wake can get the time (not tried). After a restart of the computer, a clock that was set forward makes the measured time longer. When the clock went back by about the time away or more, an open end time can get nothing.

When the owner acknowledges an approved implementation continuation, an item that still has its earlier enforced approval records the new approval and its round, and the revision is verified, promoted and merged under the usual gates. A continuation approves only its own paths. While the item has no enforced approval, for example after a rejected first plan or a handoff, nothing is recorded and a person merges the PR. A diagnostic continuation is observed, but its approval is not recorded as approval to merge.

After acknowledging an implementation amendment that has no PR, open the first PR and report `pr_opened` or use `pr_ready` to create the tracked PR. The attempt stays dispatched until the owner reports `continuation_completed` at the current PR head. That report submits the amendment for independent review and verification.

If the owner hands off a submitted revision after a current changes-required review, the accepted handoff supersedes the former owner's authority. With an amendment slot available, the new owner can request a fresh bounded amendment using the superseded revision's approved paths as the baseline. The new owner needs a new Leader approval and must acknowledge it before editing. The previous revision and approval retain their original owner in history.

For a submitted implementation revision, the current Leader first assigns an independent reviewer for the exact attempt/revision/head through `synth_city_watch_required_checks`. That assignment identifies the reviewer; CI success alone is never review authority. The assigned reviewer calls `synth_city_record_revision_review`, or `POST /api/v1/agent-teams/github-work-items/{item_id}/revision-reviews`, with `dispatch_nonce`, `revision`, a full `head_sha`, `summary`, and an `evidence_url`. First publish a comment-only review on the pull request at the exact head, then record the verdict with that review's link: `https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>`. A comment link or the pull request's own link is refused with `revision_review_evidence_invalid`. The optional `verdict` is `changes_required` (the default) or `accepted`. Reviewer identity comes from the authenticated session. A superseding disposition retains history; the reviewer may explicitly withdraw through `synth_city_withdraw_revision_review` (`POST /api/v1/agent-teams/github-work-items/{item_id}/revision-reviews/{review_id}/withdraw`).

The current Leader settles an active negative fact through `synth_city_end_submitted_revision` or `POST /api/v1/agent-teams/github-work-items/{item_id}/submitted-revision/end`, supplying `review_id`, `dispatch_nonce` and `reason`. The server rechecks reviewer assignment, source head, current sessions, owner, Leader, policy, lease and pause/HOLD fences after external reads. It supersedes the submitted revision and clears owner acknowledgement. In the usual case, resuming source work requires a fresh bounded amendment, Leader approval and owner activation.

If the submitted revision is an approved work item scope amendment, settlement escalates the item with `amendment_budget_exhausted` when the current attempt reaches `max_scope_amendments` approved amendments or `max_scope_amendment_requests` amendment requests of any outcome. The item, PR and workspace lease stay bound to the attempt. The owner can use `synth_city_request_continuation` within the existing continuation budgets. The Leader must approve the proposal, and the owner must acknowledge the delivered revision before editing. Settlement alone grants no source, independent acceptance, CI, human review or merge authority.

If a completed implementation revision's exact PR head conflicts with its base at an amendment limit, the controller can move the same attempt to `integration_update_conflict` when the scope permits that continuation reason. The owner can request a bounded implementation continuation within the completed revision's approved paths. It uses the existing continuation budgets and requires fresh Leader approval, owner acknowledgement, and independent review of the new head.

An independent `accepted` fact for the exact submitted head is settled by the current Leader, who must differ from the owner, through `synth_city_settle_accepted_revision` or `POST /api/v1/agent-teams/github-work-items/{item_id}/submitted-revision/settle-accepted`, supplying `review_id`, `dispatch_nonce` and `reason`. The server rereads every required job of the delivery policy for that head and refuses unless each is successful with GitHub Actions provenance. It also rechecks the open PR head, reviewer assignment, owner, Leader, lease, nonce and pause/HOLD fences after that read, and refuses while a negative fact or a pending approval exists. It consumes the fact and marks the revision completed. The item status, counters, budgets, approval rounds and lease do not change. This action does not mark the PR ready, merge, lift a pause or HOLD, waive a prohibition, change policy or budgets, release a lease or approve source.

Operator cancellation also accepts submitted revisions, and exhausted diagnostics after exact baseline-tree restoration. A restoration commit may have a different SHA. An already charged failed head still requires restoration; cancelling preserves budget history and the lease. Closed, unmerged submitted PRs on escalated attempts are superseded by bounded verification; that observation grants neither retry nor lease release. Cancelled or timed-out check runs remain visible and inconclusive, consume no product-failure unit, and cannot satisfy required CI. A real failed check in the same observation still charges the head once.

### Leader-run standard recoveries

The current Leader (who must differ from the owner, with no active pause or HOLD and a Supervisor bound) can execute six standard recovery routes under `/api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/`:

| Method and path | MCP tool | Purpose |
| --- | --- | --- |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/cancel-revision` | `synth_city_leader_cancel_revision` | Cancel one active or submitted revision (requires `revision_number`, `dispatch_nonce`, `operation_id`, `reason`) |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/finalize-merged/preview` | `synth_city_leader_finalize_merged` (`dry_run=true`) | Read fresh merge evidence and return `expected_context_sha256` without mutating |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/finalize-merged` | `synth_city_leader_finalize_merged` (`dry_run=false`) | Record a verified merge using `operation_id`, `expected_context_sha256`, and `reason` (performs no merge and releases nothing) |
| `GET /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace/context` | `synth_city_get_work_item_context(..., leader_release=True)` | Read `work_item_id`, `workspace_id`, and UTC lease start (`Cache-Control: no-store`) without releasing the lease |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/release-workspace` | `synth_city_leader_release_workspace` | Release a clean, readable leased workspace on a terminal item using `workspace_id`, `expected_leased_at`, `operation_id`, and `reason` |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/end-stopped` | `synth_city_leader_end_stopped` | End an escalated/failed item as `deferred` (with `target_milestone`) or `superseded` (with delivering merged PR) and release any verified clean lease |

Each route calls the underlying operator service, keeping every operator guard plus the Leader, non-owner, no-pause/HOLD, and bound-Supervisor checks.

Every mutating request carries an `operation_id`. Replaying the same request never repeats the action; a different request under the same ID is refused as `operation_conflict`. One notice per action goes to the bound Supervisor, from the Leader's own member identity, with a stable key. If the action committed but the notice failed, the response is `recovery_notice_failed` (502), the failure is recorded, and repeating the same request sends only the notice. Policy changes, limit raises, approval, merge, and dirty or unknown-state releases remain with a Team Director, an admin or the emergency key.

A refused cancel or finalize that committed nothing frees its `operation_id` for a corrected request. A workspace release commits an execution marker (`claimed:r2` → `executing:<attempt>` → `done:<attempt>`) before any external credential revocation starts; once the revoker may have run, the ID stays bound to the exact request (a different request returns `operation_conflict` and a retry returns `already_released` once `done`).

### Continuation phases

A continuation or amendment request names one phase:

> Temporary diagnostic changes (instrumentation, hosted log collection, probe edits) use phase `diagnostic` and must be reverted with `revert_diagnostic_changes`. Any change that stays in the PR, including re-adding tests or code, uses phase `implementation` and includes `push_pr_head` plus `request_verification`.

- **Example (`diagnostic`):** add a temporary log line to a probe script and read the hosted run's output. The PR returns to its approved baseline with `revert_diagnostic_changes` before the attempt can continue.
- **Example (`implementation`):** re-add a test that an earlier revision removed. The test is a permanent change, so the revision allows `push_pr_head` and `request_verification`, and the test stays in the PR.

### Reviewer binding

`synth_city_get_review_binding` (`GET /api/v1/agent-teams/github-work-items/{item_id}/review-binding`) gives an assigned reviewer `work_item_id`, `pr_number`, `dispatch_nonce`, `active_scope_revision`, and `review_link_prefix` (plus `initial_path_comparison` when a complete first-plan PR comparison exists). `review_link_prefix` is the start of the link that a verdict accepts for this pull request; the id of the review follows it. The nonce is private and only belongs in the review tools.

The caller comes from `X-Synth-City-Session-Token` (no session: `401 session_token_required`; a session without a team slot: `403 session_not_slot_bound`). Exactly two callers are allowed:

- **The team's current verifier** (enabled slot matching `verifier_roles`, neither owner nor Leader): reads fresh attempt state without a GitHub call (`409` only if there is no PR or no attempt nonce).
- **The reviewer named on the item's required-check watch:** requires the current nonce, current scope revision, exact current open PR head read from GitHub, and current delivery policy (`409 review_binding_unavailable` if unavailable or changed during read).

Everyone else gets `403 current_independent_reviewer_required`.

### Reviewer verdict for the exact head and the auto-merge gate

`synth_city_record_head_review` (`POST /api/v1/agent-teams/github-work-items/{item_id}/head-reviews`) records an explicit `accepted` or `changes_required` verdict for the pull request's exact current head, with the attempt nonce, 40-character head SHA, verdict, summary, and `evidence_url`. First publish a comment-only review on the pull request at the exact head, then record the verdict with that review's link: `https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>`. Any other link is refused with `revision_review_evidence_invalid`; the eligible reviewer's refusal also names the accepted form for this pull request, and no refusal repeats the refused link. The caller must be an authenticated current verifier slot (not the owner or Leader). Newer facts for the same head supersede older ones; an identical replay returns the existing fact.

With `merge_policy` set to `auto`, a code item merges automatically only when the latest active fact for the PR's current head is `accepted` and its reviewer still qualifies at the merge gate (subject to required checks, review-hold labels, and daily cap).

### Remaining-work report context

`synth_city_prepare_work_remaining_summary` reads the current Leader's context from `GET /api/v1/agent-teams/github-work-items/{item_id}/remaining-work-context` and turns it into the three short lines (Remaining, Estimate, Next) that the owner publishes. Only the current Leader may read it.

- **In-flight item:** exists only while a leased workspace's local head equals the published head.
- **Terminal item:** binds to the recorded verified head (`last_verified_sha`) with no leased workspace; returns `409 progress_context_unavailable` if unavailable or changed during the final fence check.
- **No authority value:** the context and published marker carry public references (`work_item_id`, `owner_slot_id`, `scope_revision`, `source_sha`, `phase`, and SHA-256 `generation`) and never expose `dispatch_nonce` (`null` in the response).
- **No GitHub write:** the route writes nothing to GitHub.

### Activation, workspace, coordination and recovery routes

Activation readiness requires a factory admin. Admins and active Directors of the target team can read workspace readiness. These reads also accept the emergency key. For each write below, see its entry in the [v4.5 authority inventory](/api/v4.5-authority#teams-and-factory-coordination). The separate Leader recovery routes retain their Mail authority.

| Route | Behavior |
| --- | --- |
| `GET /api/v1/agent-teams/presets/{preset_id}/github-scopes` | User. Lists configured GitHub repository scopes for the team preset. |
| `POST /api/v1/agent-teams/presets/{preset_id}/github-scopes` | Team Director. Adds a GitHub repository scope to the team preset. |
| `DELETE /api/v1/agent-teams/github-scopes/{scope_id}` | Team Director (`204 No Content`). Deletes a repository scope. |
| `PATCH /api/v1/agent-teams/github-scopes/{scope_id}/continuation-policy` | Team Director. Updates `continuation_enabled`, `max_continuation_revisions`, `max_continuation_failed_heads`, `max_failed_heads_per_revision` (`<= max_continuation_failed_heads`), `max_scope_paths`, and `max_scope_commands` (all integer limits `>= 1`). |
| GET `/api/v1/agent-teams/github-scopes/{scope_id}/activation-readiness` | Admin. Read only. Returns `status` (`ready` or `blocked`), `observed_at` and `blockers`. The blockers cover the bound Leader, the owner of each slot and the Agent Mail session of each member. It does not check workspaces or GitHub access. |
| `GET /api/v1/agent-teams/github-scopes/{scope_id}/workspaces` | Admin. Lists registered primary and worktree dispatch workspaces for the repository scope. |
| GET `/api/v1/agent-teams/github-scopes/{scope_id}/workspaces/readiness` | Admin, active Director of the scope's team, or operator key. Read only. Returns the scope's `workspaces` and `waiting_items`. For a member Director, each `path` is null, and the read returns `409 workspace_readiness_limit` above 64 rows in either list or `503 workspace_readiness_timeout` when the observation exceeds eight seconds. |
| `POST /api/v1/agent-teams/github-scopes/{scope_id}/workspaces` | Team Director (`201 Created`). Registers a workspace (`path`, `kind`: `worktree` default or `primary`, optional `dispatchable`, `enabled` default `true`). Returns `409` on duplicate path or invalid worktree. |
| `POST /api/v1/agent-teams/github-scopes/{scope_id}/workspaces/{workspace_id}/reprobe` | Team Director. Resets and re-enables an unleased worktree workspace (`409` if leased, `primary`, incomplete automatic provisioning, or reset failure). |
| POST `/api/v1/agent-teams/github-scopes/{scope_id}/workspaces/{workspace_id}/force-release` | Team Director. Frees a leased dispatch workspace. The body has `force` (`true`), `expected_leased_at`, a `reason` and an optional `requested_by`. A lease time that is not current returns 409 and names the current state. A workspace that is not leased returns 409 `workspace_not_leased`. The response has the workspace, `released_item_id`, `discarded_paths` and `unpushed_commits`. |
| `GET /api/v1/agent-teams/github-recovery-gate/active` | User. Returns `{"active": bool}` indicating whether the scheduler is in recovery-only mode. |
| `GET /api/v1/agent-teams/github-recovery-gate` | Admin. Returns recovery-only mode status plus active target details (`scope_id`, `work_item_id`, `pr_number`, `dispatch_nonce`, `head_ref`, `identity_matches`, `scheduler_running`, `job_scheduled`). |
| `GET /api/v1/agent-teams/configuration-observation` | Admin. Read-only bounded bulk snapshot (`observed_at`, `complete`, `presets`, `incomplete_presets`, `scopes`) for cross-team overlap review. |
| `POST /api/v1/agent-teams/git-credential` | Loopback-only (`403 loopback_required` otherwise). Mints a short-lived repository-scoped GitHub App credential (`{"username", "password"}`) for `https://github.com` after validating `workspace_token`, repository match, and kernel-derived tmux pane ownership (`501 app_auth_not_available` if not App-auth; `503 app_auth_unconfigured` if unconfigured). |
| `GET /api/v1/agent-teams/github-scopes/{scope_id}/coordination` | User (`Cache-Control: no-store`). Returns current backlog coordination summary for the scope. |
| PUT `/api/v1/agent-teams/github-scopes/{scope_id}/coordination-policy` | Team Director. Sets the coordination policy of the repository scope. The body has `expected_version`, `enabled` (default `false`), `issue_numbers` (at most 32 positive numbers, no repeats), `fallback_seconds` (300 to 86400, default 1800) and `max_daily_requests` (1 to 48, default 12). A stale version returns 409 `coordination_policy_changed`. |
| `GET /api/v1/agent-teams/github-scopes/{scope_id}/coordination-request` | User or eligible agent (`Cache-Control: no-store`). Returns the active coordination request. Only the current Leader's Mail session also gets the snapshot token for assessment. Each entry of `observations` can have `dependencies`: what the issue waits for, as this caller may know it (the same object as in the [Work API](/api/factory)). It is absent when there is nothing to say. |
| `POST /api/v1/agent-teams/github-scopes/{scope_id}/coordination-assessments` | Current Leader Mail session (`require_mail_session`). Submits a `CoordinationAssessment` (`generation`, `request_sequence`, optional `snapshot_token`, `entries` 1–32 with at most 16 unique human actions across at most 8 PRs; `409 backlog_unavailable` on upstream timeout/error). |
| `POST /api/v1/agent-teams/github-scopes/{scope_id}/owner-followups` | Mail session (`require_mail_session`, `Cache-Control: no-store`, 9s timeout). Submits an `OwnerFollowupRequest` (`work_item_id`, `action`: `watch` or `assess`, `reason`: `unfinished_authorized_work` for `watch` or `next_action_arranged`/`blocked`/`complete` for `assess`, `expected_sequence`, `followup_token`). |
| `PUT /api/v1/agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition` | Mail agent or Team Director: the current Leader's Mail session, or a Director of the team. Records a display disposition (`extra="forbid"`): `kind: "split"` (`part_issue_numbers` 2–32, `reason`) or `kind: "waiting"` (`dependency_issue_number`, `reason`); returns `{"display_state", "audit_event_id"}`. An item that has not started takes no new `waiting` mark: the answer is 409 with `{"code": "use_blocked_by_link", "message"}` as `detail`. Add a "blocked by" link to its issue on GitHub instead. |
| `DELETE /api/v1/agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition` | The same callers as the `PUT`. Clears the `waiting` or `split` mark of a pending or stopped item. The body has a `reason` (1–500 characters). Returns `{"cleared": true, "audit_event_id"}`, or `{"cleared": false}` when the item has no mark. An item that is being worked on returns 409 `disposition_invalid_work_item_state`. Clearing a mark starts nothing by itself: a pending item starts when dispatch selects it, and a stopped one still needs a retry. |
| `GET /api/v1/agent-teams/github-pull-summaries/{scope_id}/{pull_number}` | Current Leader Mail session (`require_mail_session`). Renders generated review and remaining-work blocks for a PR without writing to GitHub (`502 summary_unavailable` on upstream error). |
| `POST /api/v1/agent-teams/github-pull-summaries/{scope_id}/{pull_number}/publish` | Current Leader Mail session (`require_mail_session`). Writes or refreshes the system-owned PR summary comment (never edits the PR body); returns `{"result", "pull_number"}`. |
| POST `/api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/finalize-merged` | Admin. Settles an item whose PR merged but that the poll cannot settle. With `dry_run` set to `true`, it reads fresh merge evidence and returns the context digest, and it changes nothing. A real call needs `operation_id`, `expected_context_sha256` and a `reason`. A changed context returns 409 `finalize_merged_context_changed`. The current Leader has the same operation under `/api/v1/agent-teams/github-work-items/{item_id}/leader-recovery/finalize-merged`, with a `/preview` route. |

### Work-item dispatch, approvals, continuations, and recovery routes

| Route | Access | Behavior |
| --- | --- | --- |
| `GET /api/v1/agent-teams/presets/{preset_id}/github-work-items` | User or eligible agent | Lists tracked work items for the preset (`limit` 1–200, default `50`), newest updated first. Omits `dispatch_nonce` and private branch refs containing the nonce. A row can have `dependencies`, with the same rules as in `coordination-request`. |
| `POST /api/v1/agent-teams/dispatch-status` | Mail session | Reports agent progress/state transitions (`work_item_id`, `status`: `triaging`, `in_progress`, `ack_received`, `blocked`, `pr_opened`, `pr_ready`, `handoff_initiated`, `handoff_accepted`, `handoff_withdrawn`, `continuation_completed`, `diagnostic_completed`, or `workspace_released`, plus status-specific fields such as `pr_number`, `head_ref`, `reassign_to_slot_id`, `lease_token`, `revision`, `dispatch_nonce`, `current_head_sha`, `summary`, `evidence`). Returns `{"work_item_id", "dispatch_status", "escalation_reason", "handoff_state", "pr_number"}`. `pr_opened` and `pr_ready` answer `409 dispatch_report_context_changed` when the item changed while the report was handled, for example because an operator stopped it. Nothing of that report is saved. Read the item again before you report. |
| `GET /api/v1/agent-teams/github-work-items/{item_id}/approval-requests` | User or eligible agent: a signed-in user or a same-team Mail session (`Cache-Control: no-store`) | Lists `initial_plan` approval requests for the work item (`limit` 1–200 default `50`, optional `before_id`). For a signed-in user and a managed Supervisor, the rows leave out `dispatch_nonce` and `reason` and have `details_redacted: true`. An agent gets the same `403 not_team_member` for a missing item and for an item of another team. |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/approval-requests/{request_id}/cancel` | Team Director | Cancels a stranded initial approval request (`{"cancel": true, "dispatch_nonce": "...", "reason": "..."}`, `reason` 1–2000 chars). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/continuation-requests` | Owner Mail session + bound slot | Proposes a bounded continuation (`GithubContinuationProposalCreate`: `dispatch_nonce`, `phase`, `execution_target`, `summary`, `allowed_paths`, `allowed_actions`, `allowed_commands`, `prohibited_actions`, `max_failed_heads`, `tool_fallbacks`, `lease_token`). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/continuation-requests/{request_id}/cancel` | Mail agent or Team Director: the requesting Mail session, or a Director of the team | Cancels a pending continuation request (`404 approval_request_not_found` if absent or not a continuation request). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/ack` | Owner Mail session + bound slot | Acknowledges and activates an approved continuation or amendment revision (`{"dispatch_nonce": "...", "lease_token": "..."}`). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/checkpoint-release` | Team Director | Releases a recovery checkpoint hold (`{"release": true, "dispatch_nonce": "...", "approval_request_id": N, "stage": "decision" | "ack"}`). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/scope-revisions/{revision_number}/cancel` | Team Director | Cancels an active or submitted scope revision (`{"cancel": true, "dispatch_nonce": "...", "reason": "..."}`, `reason` 1–2000 chars). |
| `POST /api/v1/agent-teams/github-work-items/{item_id}/claim-continuation` | Owner Mail session + bound slot | Claims continuation authority and binds a leased workspace to the owner's verified tmux pane (`403 bind_unverifiable` if pane binding is absent). |
| `POST /api/v1/agent-teams/presets/{preset_id}/work-items/{item_id}/resume-attempt` | Team Director | Resumes a prepared attempt (`{"resume": true, "reassign_to_slot_id": null | N}`). |
| `POST /api/v1/agent-teams/github-work-items/{work_item_id}/abandon` | Team Director | Escalates an in-flight item (`ready_for_review`, `awaiting_human_review`, `dispatched`, or `verifying`) with optional `{"reason": "..."}` (`409 work_item_not_abandonable` in any other status). If the item changes after the request has read it, the answer is `409 work_item_context_changed` with the present `dispatch_status`, and nothing is saved or sent. |
