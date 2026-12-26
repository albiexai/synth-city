# Factory API

These observational routes return versioned Albiex Synth City factory work, milestone, repository and campaign observations. Availability depends on the installed version. Protected audit routes read the audit ledger and context keys, record review acceptance declarations, and run read-only setup preflight checks. See [Audit events and delivery metrics](#audit-events-and-delivery-metrics) and [Setup preflight](#setup-preflight). Campaign lifecycle mutations live in the [Campaigns API](/api/campaigns).

## Route classification

The access column describes v4.5. With sign-in configured, send the user session for user, admin, or assigned Team Director authority. The emergency operator key is accepted where the bootstrap admin can act. An eligible Mail session uses its separate session header. For credentials, exceptions, and the complete route list, see the [v4.5 API authority inventory](/api/v4.5-authority).

| Class | Route | Access | Behavior |
| --- | --- | --- | --- |
| Safe observation | GET `/api/v1/factory/overview`, `/api/v1/factory/work-items`, `/api/v1/factory/work-items/{item_id}`, `/api/v1/factory/milestone-states`, `/api/v1/factory/repositories`, `/api/v1/factory/repositories/{scope_id}`, `/api/v1/factory/campaigns`, `/api/v1/factory/campaigns/{campaign_id}/bottlenecks`, `/api/v1/factory/campaigns/{campaign_id}/chain`, `/api/v1/factory/campaigns/{campaign_id}/health`, `/api/v1/factory/campaigns/{campaign_id}/snapshot`, `/api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}` | User read authority with sign-in on | Reads local records, cached campaign snapshots and a bounded scheduler observation. Shared reads partition their cache by verified visibility and support `ETag` / `If-None-Match` (`304`) |
| Safe observation | GET `/api/v1/factory/metrics` | User read authority with sign-in on | Reads ledger aggregates |
| Protected observation | GET `/api/v1/factory/audit-events` | User read authority with sign-in on. Members supply a team filter. Operator key with sign-in off. | Reads ledger history |
| Protected observation | GET `/api/v1/factory/context-keys` | Admin. Operator key with sign-in off. | Reads context-key lookup tables |
| Protected observation | POST `/api/v1/factory/setup-preflight` | Admin | Checks the checkout, GitHub access, labels, base branch and selected authentication presence. It creates or changes no records |
| Protected observation | GET `/api/v1/agent-teams/github-work-items/{item_id}/scope-revisions` | User, eligible same-team Mail session, or an eligible bound external actor with sign-in on. Operator key or eligible same-team Mail session with sign-in off. | Reads revision history. Private fields are redacted for members and external actors. Private commands require admin, operator, or the matching current Mail owner. |
| Protected declaration | POST `/api/v1/factory/review-acceptances` | Admin | Records one audit declaration; never changes work state, approvals, merges, retries, leases or counters |
| Protected mutation | POST `/api/v1/agent-teams/github-work-items/{work_item_id}/retry` | Assigned Team Director, operator key, or the Mail session of the current Leader under the conditions below | Resets the item for retry after current state and eligibility checks |

A Mail session for retry qualifies only when all of these are true:

- The backend enforces Agent Mail capability tokens (`mail_capability_tokens_required=true`).
- The session comes from MCP and its mailbox is connected.
- The session belongs to the member of the team's current enabled Leader slot.

Otherwise the route returns 403 `current_leader_required`. Other team and recovery routes are in the [Agent Teams API](/api/agent-teams).

All paths below begin with `/api/v1/factory`. These GET routes read local factory records and a bounded scheduler observation. They do not dispatch, claim a lease, send or acknowledge Mail, launch a provider, change the active project, or fetch GitHub issues. With sign-in on, these observations require user read authority. With sign-in off, the listed observations and metrics have no credential requirement. Recovery reads and mutations apply the authority and state checks in the table above.

| Method and path | Response |
| --- | --- |
| `GET /api/v1/factory/overview` | Selected work counts, configured automation and observed intake |
| `GET /api/v1/factory/work-items` | Paginated safe work projections and complete filtered counts |
| `GET /api/v1/factory/work-items/{item_id}` | One safe work projection |
| `GET /api/v1/factory/milestone-states` | Bounded lists of `waiting` and `deferred` milestone issues (see [Milestone states](#milestone-states)) |
| `GET /api/v1/factory/repositories` | Paginated repository scopes with intake, poll and overlap observations |
| `GET /api/v1/factory/repositories/{scope_id}` | One repository scope observation |
| `GET /api/v1/factory/campaigns` | Paginated campaigns with their repositories and recorded issue counts (see [Campaigns list](#campaigns-list)) |
| `GET /api/v1/factory/campaigns/{campaign_id}/bottlenecks` | Whole-campaign and last-4-hours bottleneck ranking and starter diagnosis rules |
| `GET /api/v1/factory/campaigns/{campaign_id}/chain` | What waits for what in one campaign and repository (see [Campaign chain](#campaign-chain)) |
| `GET /api/v1/factory/campaigns/{campaign_id}/health` | Item time, cost and the last-four-hours bottleneck for the Overview health block (see [Campaign health](#campaign-health)) |
| `GET /api/v1/factory/campaigns/{campaign_id}/snapshot` | The campaign header and its full snapshot for the live campaign page (see [Campaign snapshot](#campaign-snapshot)) |
| `GET /api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}` | Stored snapshot pinned by a campaign ask's `referenced_version_id` (see [Pinned snapshot version](#pinned-snapshot-version)) |

## Filters and pagination

Overview and both lists accept optional `team_id`, `scope_id` and `provider`. IDs must be positive integers no larger than 2^63−1. A scope selected with a team must belong to that team. `provider` must be a registered harness ID (`claude-code`, `codex-cli`, `copilot-cli`, `opencode-cli`, `pi-cli`, `muse-cli`, `antigravity-cli`, or `omp-cli` *(isolated loopback-stub trials only)*).

For work counts/lists, provider matches the assigned owner's currently configured harness. An unassigned or invalid owner is not replaced with a default provider and does not match a provider filter. For repository selection, provider matches a configured slot in that scope's team roster; scopes have no assigned owner. These filters therefore describe different sets. Configured harness and observed session provider are separate fields.

The work list also accepts:
- `category`: `all` (default), `open`, `queued`, `active`, `review`, `attention`, `split`, `waiting`, `deferred`, `finished`, or `unknown`
- `campaign_id`: optional positive integer (1 to 2^63−1) scoping the list to one campaign
- `owner_slot_id`: optional positive integer (1 to 2^63−1) scoping the list to one team slot
- `issue_number`: optional positive integer (1 to 2^63−1) matching the exact GitHub issue number (not Factory work item ID); because issue numbers are local to a repository, more than one work item can match
- `sort`: `updated` (default), `status`, or `priority`
- `dependency`: `true` lists only the work whose links to other issues need someone to act (see [Dependency filter](#dependency-filter)). `false` is the same as no parameter

Both lists accept `limit` from 1 to 100 (default 50) and optional `cursor`. Details accept their path ID, without list filters or pagination.

The workboard defaults to `sort=updated`: most recently updated first, higher Factory ID first on ties. `sort=status` groups by the displayed category: attention, review, active, queued, waiting, split, deferred, finished, then unknown. Split parents and deliberate holds sort as split and waiting, never as attention. An item that a milestone move ended sorts as deferred, never as finished. `sort=priority` puts the smallest recorded `priority:N` first (1–9999), then items without a recorded priority. Both alternative sorts break ties by update time and Factory ID, newest first. Ordering applies to the complete filtered set, before pagination; it does not change dispatch order. An owner-filtered queued list keeps its dispatch-queue order by default. Repository lists retain update-time order.

Treat the cursor as opaque; pass `next_cursor` back with the same filters, sort and list type. Changing any of them requires starting from the first page. A response's count/list/authority reads share a database snapshot; subsequent pages can observe later changes. `updated_at` describes a persisted record update, not an execution heartbeat.

```text
GET /api/v1/factory/work-items?team_id=1&category=attention&limit=50
GET /api/v1/factory/work-items?issue_number=1574&team_id=1
GET /api/v1/factory/repositories?provider=codex-cli&limit=50
GET /api/v1/factory/work-items?campaign_id=1&dependency=true
```

The IDs in examples are synthetic. Repeated GitHub names and issues in different scopes remain independent records.

### Dependency filter

`dependency=true` lists the work that does not go on by itself because of what its issue is "blocked by" on GitHub:

- Each issue of a cycle, also one whose work has started.
- A held item with a blocker that was cancelled or reopened, that cannot be read, whose repository cannot be matched, whose merge cannot be proven, or whose merge is not in the base branch. One such blocker is enough, whatever the others are.
- An issue without the ready label, without a work item and without an undone blocker, while labelled work waits for it (`label_missing`).
- A stopped item that waited for an issue which is done now (`dependency_done`).

These are not listed: an item that only waits for open work (`blocked`), links that could not be read (`links_unread`), and an item that started before the link was made and has only a warning. An issue without a stored decision is not known yet, so it is not listed either. An empty list does not prove that nothing is blocked.

- **With the other filters:** `total`, `counts`, every order and the cursor are those of the filtered list. A cursor belongs to one value of `dependency`. In the queue of one owner the cursor ends when an item leaves the filter.
- **Issues without a work item** are in `campaign.not_started`, so they need `campaign_id`. The filter narrows that list too, and leaves the campaign's own counts as they are. As without this filter, the list is absent when `category` is neither `all` nor `open`, or with an owner or a harness selected.
- **A finished campaign** shows the state at its end. The decisions are those of today, so the filter lists nothing there.
- **What the caller may see:** the filter uses the field `dependencies` as this caller gets it. A blocker in a repository that the caller may not see stays without a name. A Supervisor gets only the items of its teams, also in `total`.

## Response envelopes

Successful responses include `schema_version: 1` and UTC ISO-8601 `generated_at`. Optional values are explicit null; arrays are empty arrays when no records match.

| Route | Additional top-level fields |
| --- | --- |
| Overview | `filters`, `counts`, `automation` |
| Work list | `filters`, `total`, `has_more`, `next_cursor`, `counts`, `items` |
| Work detail | `work_item`, optional `initial_path_comparison` |
| Repository list | `filters`, `total`, `has_more`, `next_cursor`, `repositories` |
| Repository detail | `repository` |

`total` and category counts describe the full selected dataset before pagination, including the selected category. Repository total counts scopes, not distinct GitHub names. `next_cursor` is null exactly when `has_more` is false.

Work projections contain an allowlisted `item`, team/repository context, category, nullable owner/approver/waiting/workspace, separate owner and approver session associations, policy, action observations and typed link hints. Dispatch nonces, assigned branch refs, host workspace paths, credentials/hashes, private commands and freeform recovery summaries are omitted. Last verified SHA is nullable and belongs only to the displayed PR; it is null for diagnostic execution. Treat titles and raw statuses as display text.

Work detail includes `initial_path_comparison` when a complete first-plan comparison is current. It contains the PR head and base SHAs, changed repository-relative files grouped as `in_scope`, `approved_companions`, and `outside_scope`, and an outside-scope note when applicable. Inside and outside refer to the work item scope.

## Status and action meaning

| Raw tracking status | Category |
| --- | --- |
| `pending` | queued |
| `dispatched`, `verifying` | active |
| `awaiting_human_review`, `ready_for_review` | review |
| `escalated`, `failed` | attention |
| `merged`, `completed` | finished |
| Any unrecognized state | unknown, with the raw state retained |

Finished counts describe tracking state, not measured delivery success or human acceptance. Operator-requested escalation remains attention and does not prove that the operating-system process stopped or that a terminal delivery outcome occurred. Authoritative manual and issue-update retry rules remain intact.

An action has `name`, `state`, `block_code`, `reason` and `required_actor`. Retry can be blocked by active continuation authority, pending approval or a preserved PR. The other five remedies report unknown eligibility in this API. A configured continuation flag is not permission to resume a prepared attempt. Protected mutations check the current principal and state again. Retry accepts an assigned Team Director, the configured operator key, or an eligible current-Leader MCP session. Protected revision history also checks its caller and limits private commands by principal. Agent decisions and human PR review remain separate.

Session state can be bound, offline, ambiguous or unknown. Only a verified association provides a concrete team/slot/member/MCP-session target. Nullable Mail or offline launch hints identify context, not an instruction to send, claim or launch.

Owner and approver session associations include the [shared `agent_status`](agent-teams.md#shared-agent-status) when a member is known.
Factory reads reuse their loaded records and add one bulk native identity read.
These observations describe the read snapshot; concurrent changes can invalidate them.
They send no input and save no native identity.
The legacy association state and protected action predicates retain their separate meanings.

## Repository intake and overlap

Each repository projection is one repository scope. Team automation and scope enablement determine configured enablement. Effective intake is eligible, blocked or unknown based on that configuration plus normal/recovery-only/unknown runtime mode, running/stopped/unknown scheduler state and whether its job is scheduled. Runtime has its own observation timestamp, distinct from response generation. Configuration alone does not prove intake is running.

Polling freshness is fresh, stale, never_polled, suspended or unknown. Stale means an eligible scope's last poll is older than twice the configured interval. Blocked or paused intake suspends freshness; unknown runtime remains unknown. Overview stale/never-polled counts include eligible intake only.

Overlap warns when other enabled repository scopes, in any team, have the same GitHub repository (owner and name, case ignored) and the same dispatch label. It checks local scopes outside the selected filters and returns safe other scope IDs. A warning neither merges work records nor arbitrates dispatch ownership.

## Errors

New read errors use `detail: {code, message}`.

| HTTP status | Code | Meaning |
| --- | --- | --- |
| 422 | `invalid_filter` | Invalid IDs, category, provider, limit or incompatible filters |
| 422 | `invalid_cursor` | Malformed, wrong-version, wrong-list or filter-mismatched cursor |
| 404 | `resource_not_found` | Selected team, scope or work item is absent |
| 500 | `projection_failed` | Database/projection observations could not be loaded |

```json
{"detail":{"code":"invalid_cursor","message":"Refresh from start with the selected filters."}}
```

Preserve both code and message. A read failure is an error, not a zero count. Existing protected routes retain their own string or structured error details and their 401/403/409 semantics; this contract does not rewrite them.

## Synthetic response and source

The following overview comes from checked-in disposable fixtures, not a live factory capture:

```json
{
  "automation": {
    "configured_scopes": 3,
    "enabled_scopes": 2,
    "intake_blocked_scopes": 0,
    "intake_eligible_scopes": 2,
    "intake_unknown_scopes": 0,
    "never_polled_scopes": 1,
    "paused_scopes": 1,
    "runtime": {
      "mode": "normal",
      "observed_at": "2026-09-30T11:59:00Z",
      "reason_code": null,
      "scheduler_state": "running"
    },
    "stale_scopes": 0
  },
  "counts": {
    "active": 27,
    "attention": 26,
    "finished": 26,
    "queued": 14,
    "review": 26,
    "total": 132,
    "unknown": 13
  },
  "filters": {
    "provider": null,
    "scope_id": null,
    "team_id": null
  },
  "generated_at": "2026-09-30T12:00:00Z",
  "schema_version": 1
}
```

Complete nested schemas, nullable fields and bounded reason mappings are in `backend/app/models/factory_schemas.py` and `backend/tests/factory/fixtures/v1/`. The checked-in fixtures are synthetic examples of this versioned contract.

## Milestone states

`GET /api/v1/factory/milestone-states` returns bounded lists of waiting and deferred issues across watched scopes (`team_id` and `scope_id` optional filters, positive integers up to `2^63 - 1`; `scope_id` must belong to `team_id` when both are set).

The response uses the standard versioned envelope (`schema_version: 1`, `generated_at`) plus `filters`, `waiting`, `waiting_truncated`, `deferred`, and `deferred_truncated`.

## Campaigns list

`GET /api/v1/factory/campaigns` lists the campaigns of every team for Insights, Retrospectives. It reads the database and the snapshot cache in memory. It never calls GitHub and never builds, refreshes or freezes a snapshot.

Query: `team_id`, `scope_id` (the same filters as the other routes), `status` (`live`, `finished` or `all`, the default), `limit` (1 to 100) and `cursor`. A `scope_id` keeps every campaign whose repositories include that repository's owner and name, in any team. A `scope_id` that does not belong to `team_id` returns 422. A bad `status` or `cursor` returns 422, and a `scope_id` or `team_id` that does not exist returns 404.

Each row has the team (`null` after the team was retired), the selector, the status (`active`, `finishing` or `finished`), the start and finish times, `merged` and `in_scope`, the `repositories` with their issue counts, and the `source` of the counts. A `team_id` selects the current lifetime of that team only: a campaign of an earlier team with the same id is not listed.

`merged` and `in_scope` keep the snapshot's own `coverage`, `unknown_count` and `reasons`. A value with `coverage` `partial` is a known count with some outcomes still unknown, for example a closed issue with no recorded delivery.

- **Count source.** The latest frozen snapshot, else the last live snapshot built in this process, else none. `source.kind` is `frozen` or `live`. `source.as_of` is the cutoff that the counts describe, taken from the snapshot itself. For a frozen snapshot, `source.frozen_at` is when that version was stored. The list never refreshes a count.
- **Unknown is never zero.** A number that is not recorded is `null` with a `reason`: `not_read_yet` (a live campaign with no snapshot yet, which still names the team's repositories), `incomplete_read` (a repository could not be read), `membership_read_after_cutoff`, `departure_after_cutoff` or `delivery_after_cutoff` (a gap at the cutoff leaves every repository count unknown, as it does the total), `repository_added_after_snapshot` (a live campaign covers a repository that the last snapshot does not list), `no_repositories_watched` (a live campaign whose team watches no repository now, or a frozen snapshot that recorded an empty repository list with a known zero total and full coverage; this is known, not missing evidence, so a repository filter neither keeps nor hides it), `snapshot_without_repository_counts` (a snapshot made before the counts existed), or `no_snapshot` (a finished campaign with no snapshot).
- **Before recording.** A campaign gets `before_recording` instead of `no_snapshot` only when the recording marker exists and the campaign began before it. A missing snapshot alone never says it. `finished_before_recording` counts only finished campaigns that ended before the marker. `recording_began_at` is the marker itself, the date this factory began recording (per factory, from its first start of v4.4), or `null` when there is none. The list line shows it.
- **Repository filter.** A campaign whose repositories are unknown is not kept by a `scope_id` filter. `hidden_unknown_repositories` counts the ones that the `status` filter would show. A live campaign covers exactly the repositories its team watches now, never an older snapshot's list: it stays under a repository that was added after its last snapshot, with an unknown count, and it lists none when the team watches none.

The response also has `total`, `counts` (`live` and `finished`, before the `status` filter), `has_more` and `next_cursor`.

### Campaign bottlenecks

`GET /api/v1/factory/campaigns/{campaign_id}/bottlenecks` lets external operator clients and automation read
the campaign-wide ranking without downloading the full snapshot. This read-only endpoint projects the
`bottlenecks` section from the same snapshot used by the campaign page. It uses the shared bounded read
for live and finishing campaigns and the latest validated frozen snapshot for finished campaigns.

The response contains `campaign_id`, `source` (`live`, `frozen` or `unavailable`), and `bottlenecks`.
When there is no section, both windows describe unavailable evidence with an explicit reason. A first live
build that is still running returns `source: unavailable` and reason `snapshot_building` in both windows.
Clients can poll for the completed build. Older frozen snapshots may have `snapshot_without_bottlenecks`.
A missing or invalid frozen snapshot gives `no_snapshot` or `snapshot_invalid`.

- `bottlenecks.whole_campaign` is labelled **Whole campaign**. `bottlenecks.last_four_hours` is labelled
  **Last 4 hours**, with a start no earlier than the campaign start. Each includes the actual start and cutoff.
- `stages` contains the waiting and process stages that meet both thresholds. A required check is ranked
  by repository, recorded app and name. Review is ranked per verifier. Time uses the shared stage credits
  after clipping to the window. It excludes active and unaccounted time. `share` is a fraction of recorded
  waiting and process credits.
- `items` on a stage counts distinct issues with credited time. Retries do not increase that count. The
  thresholds are 5 issues and 10% inclusive. Each stage includes its median credited seconds per issue.
  A complete read with no qualifying stage has state `below_thresholds` and names the largest observed stage,
  when one exists. That stage can have `small_sample` set.
- `coverage` and `unknown_reasons` describe the underlying evidence. Partial values describe recorded data.
  Both windows carry the campaign attribution gaps. Credited time for an unidentified actor contributes to
  the denominator and leaves actor coverage partial. Missing time is `null`. A partial read with no
  qualifying stage has state `unknown`. A fully recorded quiet window reports zero time and zero items.
- `diagnosis` on each ranked stage, and on each window's `largest_observed`, says what the starter rules found. `rules` lists each rule that applies to the stage's kind: a required check has rules 3, 4 and 5, a decision wait has rule 1, and an effort or ceiling wait has rule 2. Each entry has the `condition` the page shows when it fires and a `state` of `fired`, `not_fired` or `not_evaluable`. It also has the `lever`, the kind of fix (`standing_decision`, `setting` or `repository_change`), with a `lever_name` that says what the fix acts on and never gives a value or a repository-specific change. `evidence` gives counts with their n, unit, window and coverage. A `reason` explains why a rule can't be evaluated, and an incomplete count is never reported as `not_fired`. When no rule fired, `investigate_actor` names the stage's responsible actor, for "Investigate". Rule 4 (a flaky check: 3 or more distinct pull-request heads each show a failure followed by a pass for the same check) uses the campaign's check outcome for that check, with its coverage as recorded. When check apps with different ids share the stage's name, it is `not_evaluable` with `check_identity_ambiguous`, because per-app counts can't show the distinct heads. Rule 3 (one required check takes 25% or more of item time across 10 or more items) divides the stage's credited time by the campaign's item time. It is evaluated only when the CI section's `item_time_share` has full coverage; otherwise it is `not_evaluable` with `item_time_share_unavailable`, followed by the share's recorded reasons. It also needs exactly one required check behind the stage. When check apps with different ids share the stage's name, it is `not_evaluable` with `check_identity_ambiguous`, because the stage's time and item count would pool them. Both thresholds are compared exactly, from the recorded microseconds, without floating-point rounding: a share of exactly 25% fires, and any recorded shortfall does not, down to a fraction of a microsecond in a split credit. Rule 5's twice-the-median test is exact in the same way. When those exact values aren't available, the rule is `not_evaluable` with `exact_credit_unavailable` or `exact_queue_unavailable`; they are not stored, so the stored diagnosis is what a frozen snapshot shows. Rule 5 (the median queue time with 3 or more pull requests running checks is at least twice the median with one) uses `ci.queue_under_load`. Those medians come from GitHub Actions jobs only, so a check from another app is `not_evaluable` with `queue_not_reported_by_check_app`. A median that is unknown or has partial coverage is `not_evaluable` (`queue_load_unknown`, `queue_load_partial`), because a partial median is no bound either way. Rule 1 (small correction batches take 25% or more of waiting time across 5 or more items) applies to the Leader's decision stage; another actor's is `not_evaluable` with `not_a_leader_decision`. A correction batch is a continuation or scope-amendment request made after the item's latest exact-head or revision review required changes. It is small when its approved path set adds 2 or fewer paths to the preceding approved revision's set. The rule compares exact time from recorded microseconds against the campaign's waiting-on-someone time, and that time must be fully recorded, or it is `not_evaluable` with `waiting_time_unavailable`. A wait whose request kind or path baseline isn't recorded can only add to the share: a recorded share that already reaches 25% fires, and otherwise the rule is `not_evaluable` with `wait_kind_not_recorded`, never `not_fired`. Its evidence is the small-correction share and the share of waits of unrecorded kind, each with its item count. Rules 1 to 5 use the campaign's evidence, so in the last-4-hours window they are `not_evaluable` with `evidence_whole_campaign_only`. Rule 2 (recorded factory-caused intervals take 20% or more of the attempt time of an item that reached its effort limit or ceiling) applies to the effort and ceiling stages. An attempt reached its limit at its first effort or ceiling wait, and its attempt time runs from dispatch to that moment. Its factory-caused time is the union, counted once, of its provider-blocked intervals, its owner-observation waits and pauses, and the `poll_rolled_back` window of its repository, compared exactly. The rule fires when any such item reaches 20%. When one has no factory interval recorded in its window, the rule is `not_evaluable` with `factory_intervals_not_recorded` rather than `not_fired`, and with no item at its limit it is `not_evaluable` with `limit_not_reached`. The findings table keeps one `poll_rolled_back` row per repository, so only the latest window is known. Snapshots frozen before v9 have no `diagnosis`, those frozen before v10 keep rules 3 and 5 as pending, those frozen before v11 keep rule 1 as pending, and those frozen before v12 keep rule 2 as pending.
- The optional `previous_top` query parameter takes the exact top stage's `key` from the caller's last complete
  whole-campaign view. Use an empty string when that view had no qualifying stage. Omit it on the first visit.
  `new_since_last_visit` is `null` without a comparison or when current coverage is incomplete. The client
  owns visit persistence and should keep it scoped to the campaign.

### Campaign health

`GET /api/v1/factory/campaigns/{campaign_id}/health` returns what the Overview campaign health block shows. It is read only and applies nothing. A finished campaign reads its latest frozen snapshot and builds nothing. A live campaign uses the campaign snapshot service and its short cache, as the bottleneck route does.

- `source` is `live`, `frozen`, `building` (a live campaign whose initial snapshot is still being built), or `unavailable` (a finished campaign with no snapshot). `as_of` is the cutoff that the numbers describe.
- `item_time` is the snapshot's item time by size band: for each band, the delivered items, the timed items, the median and the p85 in seconds, `small_sample`, `coverage` and `unknown_reasons`. When it is missing, `item_time` is `null` and `item_time_reason` says why (`snapshot_building`, `no_snapshot`, `snapshot_without_item_time`, or `item_time_invalid`).
- `bottleneck` is the `last_four_hours` window of the ranking, with the window label, its start and cutoff, and its stages. When it is missing, `bottleneck` is `null` and `bottleneck_reason` says why (`snapshot_building`, `no_snapshot`, `snapshot_without_bottlenecks`, or `last_four_hours_invalid`).
- `actor_labels` maps snapshot member actor identifiers to their display names for the bottleneck window's stages.
- `cost` is the API-equivalent cost headline so far (covering readable Claude Code and Codex CLI sessions), with `value_usd`, `coverage` (`full`, `partial`, or `unavailable`), `members_total`, `members_known`, `unknown_members` (each with `member` and `reason`), `prices_as_of`, `reasons`, and optional `unattributed` (`events`, `value_usd`, `reasons` when usage events cannot be attributed to a member). Unknown is never zero: `value_usd` is `null` when nothing can be established, with reasons such as `cost_not_recorded`, `snapshot_building`, `no_snapshot`, or `cost_section_invalid`.

### Campaign chain

`GET /api/v1/factory/campaigns/{campaign_id}/chain?scope_id=` returns the campaign's issues in columns and lanes, with what holds what. It reads the database only, so it answers while GitHub is down, and `observed_at` and `links_read_at` (the oldest) say how old the facts are.

- `repositories` lists the campaign's repositories. With several and no `scope_id`, `scope_id` is `null` and the lists are empty.
- `stations` are the placed issues (`column`, `lane`, `row`, `state` and all `states`), `links` go `from` a blocker `to` the issue that waits, and `longest` is the longest remaining chain. It counts issues, not time.
- `outside` lists undone blockers from outside the campaign. Their `id` (`outside-1`, …) is the order in this response, and a station names them by it.
- A blocker in a repository that the reader may not see has `hidden: true` and no repository, number, title or address. The rules are those of the Work page.
- `problems` are cycles, unread or incomplete links and cancelled blockers. An issue in or behind a cycle has no column: it is in `unplaced`, and its `problem` is an index into `problems`.
- `pull` is the merged pull request that delivered the issue, else the open one of its work item.

An unknown campaign or a retired team gives `404 resource_not_found`. A `scope_id` of another team gives `422 invalid_filter`. The answer can be up to 5 seconds old.

### Campaign snapshot

`GET /api/v1/factory/campaigns/{campaign_id}/snapshot` returns what the live campaign page shows: the campaign header and its full snapshot. It is read only. It writes no row and applies nothing. A finished campaign reads its latest frozen version and builds nothing. A live or finishing campaign uses the campaign snapshot service and its short cache, as the bottleneck and health routes do.

- `campaign` is the header: `id`, `selector`, `status` (`active`, `finishing` or `finished`), `started_at`, `finished_at` and `team` (its `id` and `name`). `team` is `null` when the campaign's team was retired.
- `source` is `live`, `frozen` or `unavailable`. `frozen_at` is when the frozen version was stored. It is `null` for the other two sources.
- `snapshot` is the full snapshot, or `null`. It has the counts, `item_time`, `time_went`, `bottlenecks`, `flow`, `size`, `ci` and `friction`. A version stored before a section existed has that section as `null`. An absent section is never an empty or a zero one.
- `reason` says why `snapshot` is `null`: `no_snapshot` (a finished campaign with no stored version) or `snapshot_invalid` (the stored version cannot be read). It is `null` when there is a snapshot.
- An id that is not between 1 and 2^63−1 returns 422. An unknown campaign returns 404.

**One repository.** The optional query parameter `repository` (`owner/name`, not case-sensitive) restricts the read to one repository of a campaign that watches several. The membership is cut to that repository before the snapshot is built, so every section that reads the members is recalculated by the same rules as the campaign's: the counts, `item_time`, `time_went`, `bottlenecks`, `flow`, the pull request and line counts in `size`, `ci` and `friction`'s merges and waits. The `repositories` list holds that repository only.

- `scope` says what the read covers: `kind` is `campaign` or `repository`, `repository` is the name as the campaign spells it, and `team_wide` lists the field paths that a repository read does not split, because they belong to the team's members and the host: `cost`, `size.mail_messages`, `size.mail_by_role`, `size.team_size`, `size.model_changes`, `size.member_changes`, `metrics.rate_limited_seconds` and `friction.rate_limited_time`. In a campaign-wide read `team_wide` is empty.
- A repository that the campaign does not watch returns 404 with `repository_not_in_campaign`. A malformed value (not `owner/name`, or longer than 200 characters) returns 422.
- A finished campaign has only its campaign-wide frozen version. A repository read of it returns `source: unavailable`, no snapshot and `reason: repository_view_not_stored`. It never rebuilds from GitHub. When that frozen version lists every repository of the campaign with a complete read, a name that it does not list returns 404 `repository_not_in_campaign`. When it cannot establish the full set (an older version, or an incomplete read), the answer stays `unavailable`.
- In a repository read, evidence that another repository recorded does not make this repository's figures unknown: a check run, a member error or a delivery is counted for the repository that it names. Evidence that names this repository, or whose repository cannot be established, keeps its uncertainty.
- A repository read has its own short cache entry, so it never replaces the campaign-wide entry that the Overview and the list read.

### Pinned snapshot version

`GET /api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}` returns the stored snapshot identified by a campaign ask's `referenced_version_id` (see [Campaigns API — Director Asks and Lessons](/api/campaigns#director-asks-and-lessons)). Both path IDs must be positive integers up to `2^63 - 1` (`422 invalid_filter` otherwise).

The response contains `snapshot_version_id`, `snapshot_version`, `calculation_version`, `cutoff`, and `snapshot`. Missing campaigns return `404 resource_not_found`; missing pinned versions return `404` (`campaign_ask_pin_not_found`); other `AskError` conditions return `409` with `{"code": ..., "message": ...}`.

## Audit events and delivery metrics

These GET routes read the observation ledger and its context-key index. They never fetch GitHub facts and never change a record. The [audit and metrics guide](/guide/factory-audit-and-metrics) explains the numbers.

| Method and path | Authentication | Parameters |
| --- | --- | --- |
| GET `/audit-events` | User read authority with sign-in on. Members supply a team filter. Operator key with sign-in off. | `page` (default 1), `page_size` (1–100, default 25), `event_kind`, `team_context_key`, `scope_context_key`, `item_context_key`, `team_id`, `scope_id`, `item_id`, `occurred_after`, `occurred_before` |
| GET `/context-keys` | Admin. Operator key with sign-in off. | None |
| GET `/metrics` | User read authority with sign-in on | `window_start`, `window_end` (required), `filter_scope` (`all` or `scoped`), `team_context_key`, `scope_context_key` |

`GET /api/v1/factory/context-keys` returns `{"teams": [...], "repositories": [...]}` for populating Audit filters across current and retired resources without allocating keys. Each entry has `context_key` (`null` for a live resource with no recorded events yet), `display_name` (current name or last stored snapshot name), `retired_at`, `event_count`, and `current` (`bool`). A renamed team keeps its context key and appears once under its current name.

Audit events accept pagination, context filters, and optional `occurred_after` / `occurred_before` UTC timestamps (naive timestamps are treated as UTC). Metrics accept a required time window and context filters, without pagination. Agent session tokens do not authorize audit reads. With sign-in on, audit reads return 401 for a missing or invalid credential and 403 if a member omits the team filter. With sign-in off, an unconfigured operator key returns 503 and a missing or invalid operator header returns 401.

An audit page has `items`, `total`, `page`, `page_size`, the applied keys and `snapshot_labels` (the observed snapshot keys in the page). Each item has its kind, source, record kind, fact source and fact time, actor kind and reference, live links and context keys, a typed safe `context_snapshot`, a sanitized reason, allowlisted before and after values, and the action, delivery and completion outcomes. Member and session IDs, operation identities and replay keys are not returned. `live_links_available` is false when every live link was removed by deletion.

A current-ID filter (`team_id`, `scope_id`, `item_id`) resolves the active context key of the current resource lifetime, without writing. An ID with no recorded lifetime returns no events. A context key also addresses its own history after deletion; a reused numeric ID has a new key.

A metrics window has `window_start`, `window_end`, `filter_scope`, `counting_unit_note`, `instrumentation_start`, `available_interval_start`, `available_interval_end`, `missing_intervals` and `metrics`. `instrumentation_start` is the installed coverage marker, not the first event. A `scoped` request without a key returns no metrics. Each sample has `name`, `counting_unit`, `value` (null when unknown), `sample_count`, `unknown_count`, `excluded_count`, `unknown_reasons`, `source` and `coverage`. Ledger samples say `full`, `partial` or `unavailable` coverage. Outcome samples count one current result per tracked attempt. Present-state samples name their population. A key without a current resource gives unknown present-state values.

### Review acceptance declarations

POST `/review-acceptances` records one review acceptance from a trusted source. It requires admin authority through an admin session or the emergency operator key. It is observational: it never changes work state, approvals, merges, retries, leases or counters.

| Field | Rule |
| --- | --- |
| `declaration_id` | 8–64 characters (`A-Z a-z 0-9 . _ : -`). The idempotency key. |
| `work_item_id` | An existing work item. |
| `attempt` | The attempt key `item:{id}:launch:{launch}:revision:{revision}` of that item. |
| `artifact` | `owner/repo/pull/N` in the item's repository. |
| `version` | The 40-character lowercase commit SHA that was reviewed. |
| `reviewer` | The attributed reviewer. `operator`, `shared-operator-credential` and `member:` references are refused. |
| `reviewer_kind` | `human`, as declared by the source. |
| `independent` | As declared by the source. |
| `decision` | `accepted` or `rejected`. |
| `occurred_at` | The review time, with a timezone, not in the future. |
| `source_kind`, `source_ref` | `github_review`, `signed_record` or `operator_attested`, and a safe source reference. |

Responses:

- 201 with `event_id`, `operation_id`, `counted` and `delivery_established` when the declaration is recorded.
- 200 with the stored result for an exact replay.
- 409 with `refusal` when the declaration does not bind: `attempt_unrelated`, `artifact_unrelated`, `version_changed`, `version_unrelated`, `work_item_not_found` or `replay_conflict`. The refusal is recorded as a rejected event.
- 422 for a field that breaks the contract. Authority refusals return 401, 403, or 503, with no write.

An accepted, independent, human declaration for a design item also records delivery of that exact version. The recording credential is stored as the recording actor, separate from the reviewer.

## Setup preflight

POST `/api/v1/factory/setup-preflight` checks repository setup prerequisites for guided configuration. It requires admin authority through an admin session or the emergency operator key. It is an observation: it creates or changes no records, creates no labels and starts no issue intake. It reads the local checkout and GitHub.

| Request field | Rule |
| --- | --- |
| `repo_owner`, `repo_name` | 1–100 characters (`A-Z a-z 0-9 . _ -`) |
| `repo_path` | The primary checkout path, 1–2048 characters |
| `dispatch_label`, `design_label` | 1–100 characters |
| `dispatch_auth_mode` | `token` or `github_app` |
| `base_ref` | Default `origin/HEAD`, 1–255 characters |
| `include_suite_suggestions` | Boolean, default `false`. When `true` and repository/base-branch checks succeed, samples GitHub Actions workflow jobs on the resolved base branch to populate `test_suite_suggestions`. |

The response has:

- `status`: `ready`, `blocked` or `unknown`.
- `observed_at` and `checked_at`.
- `checks`: one entry for each check, with `status` (`ready`, `blocked` or `unknown`), a short `code` and a `remedy`.
- `test_suite_suggestions`: list of suggested repository test suites (empty unless `include_suite_suggestions` is `true`).
- `configuration_presence`: allowlisted setting names mapped to `true` or `false` only. It never contains values, key-file paths, hashes or raw environment output.
- `host_guidance`: static host-procedure steps.

A `ready` result describes this observation only. It does not verify model access or credential validity for later work. Activation in the guided flow needs a fresh `ready` result. The route checks admin authority before running its observations.
