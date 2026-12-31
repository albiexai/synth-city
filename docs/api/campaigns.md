# Campaigns API

Manage campaign lifecycles, finish workflows, frozen snapshots, pace summaries, Director asks, lessons, and campaign design review verdicts.

All write and interactive campaign routes live under `/api/v1/agent-teams`. Read-only campaign projections (`GET /api/v1/factory/campaigns`, `/campaigns/{campaign_id}/health`, `/campaigns/{campaign_id}/snapshot`, `/campaigns/{campaign_id}/snapshot/versions/{version_id}`, and `/campaigns/{campaign_id}/bottlenecks`) are documented in the [Factory API](/api/factory#campaigns-list).

## Authorization

Team Director means a Director of the target team or the emergency key (`X-Synth-City-Operator-Token`). See the [v4.5 API authority inventory](/api/v4.5-authority).

| Route group | Access | Notes |
| --- | --- | --- |
| `GET /api/v1/agent-teams/campaigns/{campaign_id}/pace-summary`, `GET /api/v1/agent-teams/campaigns/{campaign_id}/asks` | User | Any signed-in user. Read-only |
| `GET /{preset_id}/campaign/start`, `PATCH /{preset_id}/campaign/start`, `GET /campaigns/{campaign_id}/finish`, `PATCH /campaigns/{campaign_id}/finish/time-limit`, `POST /campaigns/{campaign_id}/finish/freeze-now`, `POST /campaigns/{campaign_id}/snapshot/recompute`, `POST /campaigns/{campaign_id}/pace-summary`, `POST /campaigns/{campaign_id}/asks`, `POST /campaigns/{campaign_id}/asks/{request_id}/lesson`, `POST /campaign-design-findings/{finding_id}/accept`, `POST /campaigns/{campaign_id}/design-delivery/{scope_id}/{issue_number}/accept` | Team Director | Requires a Director assigned to the team, or the emergency key, over a direct UI or operator API path; current Mail sessions receive `403 director_action_not_via_mail` |
| `POST /api/v1/agent-teams/{preset_id}/campaign` | Team Director with typed confirmation | Requires `"confirm": "START"` alongside the request fields (`400 director_confirmation_required` otherwise) |
| `POST /api/v1/agent-teams/campaigns/{campaign_id}/finish` | Team Director with typed confirmation | Requires `"confirm": "FINISH"` alongside the request fields (`400 director_confirmation_required` otherwise) |
| `POST /api/v1/agent-teams/campaign-summaries/{request_id}`, `GET /api/v1/agent-teams/campaign-design-reviews`, `POST /api/v1/agent-teams/campaign-design-reviews/{review_id}/verdict` | Mail agent (bound slot) | Requires `X-Synth-City-Session-Token` bound to a team slot (`require_mail_session` + `require_session_slot`) |

## Campaign Lifecycle

### Preview Campaign Start

```http
GET /api/v1/agent-teams/{preset_id}/campaign/start
X-Synth-City-User-Session: <user_session>
```

Reads candidate milestone/label selectors across the team's watched GitHub scopes and, when available, returns a suggested `first_dispatch` (`started_at`, `source`).

- Returns `404 campaign_team_not_found` if the team does not exist.
- Returns `409 campaign_already_active` if the team already has an active or finishing campaign.

### Start Campaign

```http
POST /api/v1/agent-teams/{preset_id}/campaign
X-Synth-City-User-Session: <user_session>
```

Starts a new active campaign for the team (returns `201 Created`). Requires typed Director confirmation `"confirm": "START"`.

```json
{
  "confirm": "START",
  "selector": "milestone:v4.4",
  "started_at": "2026-10-01T12:00:00Z"
}
```

- `selector` (required): campaign issue selector string.
- `started_at` (optional): UTC timestamp (defaults to current server UTC time). Malformed timestamps fail standard `422` schema validation; out-of-range/overflowing timestamps return `422 campaign_start_invalid`, and future timestamps return `422 campaign_start_in_future`.
- Returns `{"campaign_id", "preset_id", "selector", "status", "started_at"}`.

### Adjust Campaign Start

```http
PATCH /api/v1/agent-teams/{preset_id}/campaign/start
X-Synth-City-User-Session: <user_session>
```

Adjusts `started_at` on the team's active campaign using compare-and-set. Unknown request fields are rejected (`extra="forbid"`).

```json
{
  "started_at": "2026-10-01T10:00:00Z",
  "expected_started_at": "2026-10-01T12:00:00Z"
}
```

- Returns `409 campaign_start_changed` if `expected_started_at` no longer matches the stored start time, or `409 campaign_not_active` if the campaign is not active.
- Returns `{"campaign_id", "preset_id", "selector", "status", "started_at"}`.

## Finishing, Freezing, and Snapshots

### Preview Campaign Finish

```http
GET /api/v1/agent-teams/campaigns/{campaign_id}/finish
X-Synth-City-User-Session: <user_session>
```

Observes current campaign membership and returns open issues (`open_issues`), current `status`, `staged_snapshot_id` (when already finishing or finished), and any `design_blockers` or `design_review_notes` that block finishing.

### Start Campaign Finish

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/finish
X-Synth-City-User-Session: <user_session>
```

Moves an active campaign to `finishing`, captures the immutable staged candidate snapshot (version `0`), and sends the finish retrospective ask batch to eligible roles with a default 2-hour (`7200` second) freeze deadline. Requires typed Director confirmation `"confirm": "FINISH"`.

```json
{
  "confirm": "FINISH",
  "expected_open_issues": [
    ["owner/repo", 123]
  ],
  "expected_other_factory_issues": []
}
```

- `expected_open_issues` (required): exact list of `[repo, issue_number]` pairs reviewed in the finish preview. If open issues changed since preview, returns `409 campaign_finish_preview_changed`.
- `expected_other_factory_issues` (default: empty): the pairs of the open issues that the preview marked with `other_factory`. These issues have only the ready label of another factory and stay open. If this set is not the same at confirmation, returns `409 campaign_finish_preview_changed`.
- If unresolved design review work still blocks finishing, returns `409` with `{"code": "campaign_finish_design_blocked", "message": "..."}`.
- If the team has no live sessions or all finish asks are immediately satisfied, the campaign advances directly to `finished` and publishes frozen snapshot version `1`.

### Update Finish Time Limit

```http
PATCH /api/v1/agent-teams/campaigns/{campaign_id}/finish/time-limit
X-Synth-City-User-Session: <user_session>
```

Sets the freeze deadline of a `finishing` campaign to `staged.created_at + duration_seconds`.

```json
{
  "duration_seconds": 3600
}
```

- `duration_seconds` must be a positive integer (non-positive or non-integer values fail standard `422` schema validation; overflowing deadlines return `422 campaign_finish_deadline_invalid`).
- Returns `{"campaign_id", "deadline_at"}`. Returns `409 campaign_not_finishing` if the campaign is not in `finishing` state.

### Freeze Campaign Now

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/finish/freeze-now
X-Synth-City-User-Session: <user_session>
```

Immediately seals pending finish replies, publishes frozen snapshot version `1` with recorded lessons/views, transitions the campaign to `finished`, and enqueues the pace summary request. Returns the published frozen snapshot payload.

### Recompute Frozen Snapshot

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/snapshot/recompute
X-Synth-City-User-Session: <user_session>
```

Appends a new frozen snapshot version for a `finished` campaign (returns `204 No Content`).

- Returns `422 invalid_filter` if `campaign_id` is out of range (`1` to `2^63 - 1`), `404 campaign_not_found` if absent, and `409 campaign_snapshot_not_frozen` if the campaign is not `finished`.

## Pace Summaries

### Read Pace Summary

```http
GET /api/v1/agent-teams/campaigns/{campaign_id}/pace-summary
GET /api/v1/agent-teams/campaigns/{campaign_id}/pace-summary?version_id=42
```

Read-only endpoint for any signed-in user, returning the latest pace summary request state and answered summary:

- `status`: `not_requested`, `due`, `open`, `answered`, `closed` (open requests expire 24 hours after delivery), or `no_author` (set when no bound Supervisor or enabled Leader was available at delivery time).
- `author_role`: `supervisor`, `leader`, or `null`.
- `pace_summary`: `null` or `{snapshot_version_id, snapshot_version, author_role, author_label, findings, created_at, stale}`. When `version_id` is provided, filters answered summaries to that snapshot version ID.

### Ask for Pace Summary Again

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/pace-summary
X-Synth-City-User-Session: <user_session>
```

Director-only action (`201 Created`) that closes any pending pace request for a `finished` campaign and sends a fresh request pinned to the latest frozen snapshot version (addressed to the team's bound Supervisor when present, otherwise the current enabled Leader).

- Returns `404 campaign_not_found`, `404 campaign_ask_role_unavailable`, or `409 campaign_summary_not_frozen`.

### Submit Pace Summary (Team Leader)

```http
POST /api/v1/agent-teams/campaign-summaries/{request_id}
X-Synth-City-Session-Token: <session_token>
```

Used by the assigned team Leader (MCP tool `synth_city_submit_campaign_summary`) to submit verified findings for a pace summary Mail root `request_id`. *(External bound Supervisors submit to `POST /api/v1/external/agent-mail/campaign-summaries/{request_id}` with `Authorization: Bearer <token>`; see [Agent Mail API](/api/agent-mail#external-local-orchestration).)*

```json
{
  "snapshot_version": 1,
  "findings": [
    {
      "title": "CI checks dominated waiting time",
      "figures": [
        { "path": "ci.item_time_share.value", "value": "0.42", "unit": "fraction" }
      ],
      "reading": "Required checks accounted for the largest share of item time.",
      "links": ["#campaign-ci"]
    }
  ]
}
```

- Every quoted figure is validated against the pinned snapshot catalog (converted seconds-to-minutes/hours and fraction-to-percent are supported).
- Between `1` and `12` findings, each with `1` to `6` figures, single-line `title` (1–80 chars), `reading` (1–1200 chars), and optional section anchors from `#campaign-size`, `#campaign-flow`, `#campaign-bottlenecks`, `#review-rounds`, `#where-the-time-went`, `#campaign-friction`, `#campaign-ci`, `#agents-views`.
- Exact replays of an answered request return the stored summary; conflicting payloads return `409 campaign_summary_already_recorded`.
- Validation errors return `422` with code `campaign_summary_path_unknown`, `campaign_summary_figure_unknown`, `campaign_summary_figure_mismatch` (with `figures` detail), `campaign_summary_size_invalid`, or `campaign_summary_anchor_unknown`. Other refusals: `403 campaign_summary_wrong_author`, `404 campaign_summary_request_not_found`, `409 campaign_summary_request_closed`, `409 campaign_summary_version_mismatch`.

## Director Asks and Lessons

### List Campaign Asks

```http
GET /api/v1/agent-teams/campaigns/{campaign_id}/asks
```

Read-only endpoint for any signed-in user, returning `list[CampaignAskView]`. Each ask includes `id`, `campaign_id`, `role` (`leader`, `supervisor`, or `verifier`), `agent_key`, `agent_label`, `status` (`open`, `answered`, or `superseded`), `kind` (`director` or `finish`), `role_question`, `director_question`, `created_at`, `referenced_version_id`, `referenced_version`, `page_link`, `calculation_version`, `current_version_id`, `version_changed`, `stale`, `metrics_unchanged`, `state` (`known` or `unknown`), `unknown_reason`, `reply`, and `lesson`.

To inspect the exact snapshot pinned by an ask, call `GET /api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}` (see [Factory API](/api/factory#pinned-snapshot-version)).

### Create Campaign Ask

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/asks
X-Synth-City-User-Session: <user_session>
```

Freezes the current campaign figures into a pinned snapshot version and sends the role question (plus optional `director_question`) via Agent Mail (`201 Created`). Unknown fields are rejected.

```json
{
  "role": "leader",
  "member_id": null,
  "director_question": "Why did review rounds increase in the second half?",
  "acknowledge_verifier_warning": false
}
```

- `role` (required): `leader`, `supervisor`, or `verifier`.
- `member_id` (optional positive integer): selects the verifier slot's member when `role` is `verifier`.
- `director_question` (optional, max 2000 chars).
- `acknowledge_verifier_warning` (boolean, default `false`): confirms sending an ask when the verifier warning applies.
- Refusals return `{"code": ..., "message": ...}`: `404 campaign_ask_role_unavailable`, `409 campaign_ask_not_available`, `409 campaign_ask_open`, `409 campaign_ask_verifier_warning`.

### Record Lesson from Answered Ask

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/asks/{request_id}/lesson
X-Synth-City-User-Session: <user_session>
```

Records a single Director lesson on an answered ask (`request_id` is the Mail ask ID).

```json
{
  "text": "Keep required CI suites under 5 minutes so retries stay fast."
}
```

- `text`: 1–2000 characters.
- Refusals: `404 campaign_ask_not_found`, `409 campaign_ask_not_answered`, `409 campaign_ask_lesson_recorded`.

## Campaign Design Reviews

### List Campaign Design Reviews

```http
GET /api/v1/agent-teams/campaign-design-reviews
X-Synth-City-Session-Token: <session_token>
```

Returns features whose tracked work has merged and are awaiting independent design verification for the calling bound verifier session (MCP tool `synth_city_list_campaign_design_reviews`).

### Record Campaign Design Verdict

```http
POST /api/v1/agent-teams/campaign-design-reviews/{review_id}/verdict
X-Synth-City-Session-Token: <session_token>
```

Records an independent verifier verdict for the exact 40-character integration commit SHA reviewed (MCP tool `synth_city_record_campaign_design_verdict`). Strict typing and `extra="forbid"` apply.

```json
{
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "verdict": "differs",
  "run_notes": "Checked desktop and mobile previews against the feature design.",
  "evidence": [
    {
      "kind": "screenshot",
      "url": "https://example.org/evidence/desktop-1440.png",
      "viewport": 1440
    }
  ],
  "findings": [
    {
      "element": "Primary action button",
      "kind": "differs",
      "severity": "major",
      "detail": "Button wraps onto two lines at 1440px."
    }
  ]
}
```

- `verdict`: `matches`, `differs`, or `missing`. `findings` must be empty when `verdict` is `matches`, and non-empty (up to 50 items, at least one matching `verdict`) when `verdict` is `differs` or `missing`.
- `evidence` (at least 1 item): `kind` is `screenshot` (requires positive `viewport`) or `output` (`viewport` must be `null`); `url` must be a stable HTTPS URL without credentials, query parameters, or whitespace.
- Refusals include `403 design_reviewer_required`, `404 design_review_not_found`, `409 design_review_context_changed` / `design_verdict_already_recorded` / `design_integration_head_changed` / `design_integration_head_unavailable` / `design_membership_unavailable`, and `422 design_evidence_viewports_mismatch`.

### Accept a Design Review Finding

```http
POST /api/v1/agent-teams/campaign-design-findings/{finding_id}/accept
X-Synth-City-User-Session: <user_session>
```

Director-only action accepting one unresolved design finding with an explicit `reason` (1–2000 characters). Preserves any existing follow-up issue link. Refusals include `403 design_acceptance_director_required`, `404 design_finding_not_found`, `409 design_review_context_changed` / `design_finding_already_accepted`, and `422 design_acceptance_reason_required`.

```json
{
  "reason": "Accepted as an intentional layout simplification for v4.4."
}
```

### Accept Design Delivery for a Feature

```http
POST /api/v1/agent-teams/campaigns/{campaign_id}/design-delivery/{scope_id}/{issue_number}/accept
X-Synth-City-User-Session: <user_session>
```

Director-only action accepting design delivery for a specific feature issue in the campaign, bound to the exact 64-character lowercase SHA-256 `feature_digest` observed in the finish preview. Refusals include `403 design_acceptance_director_required`, `409 design_review_context_changed` / `design_membership_unavailable` / `design_delivery_already_accepted`, and `422 design_acceptance_reason_required`.

```json
{
  "feature_digest": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "reason": "Verified manually against the preview build."
}
```

## Error Codes

| Status | Codes | Meaning |
| --- | --- | --- |
| `400` | `director_confirmation_required` | Typed confirmation (`"START"` or `"FINISH"`) missing or mismatched |
| `403` | `director_action_not_via_mail`, `campaign_summary_wrong_author`, `design_reviewer_required`, `design_acceptance_director_required` | Mail session tried a Director action, wrong author submitted a pace summary, or caller lacks verifier/Director design-review authority |
| `404` | `campaign_not_found`, `campaign_team_not_found`, `campaign_ask_not_found`, `campaign_ask_role_unavailable`, `campaign_summary_request_not_found`, `design_review_not_found`, `design_finding_not_found` | Target team, campaign, ask, author role, pace request, design review, or finding absent |
| `409` | `campaign_already_active`, `campaign_not_active`, `campaign_start_changed`, `campaign_not_finishing`, `campaign_finish_preview_changed`, `campaign_finish_design_blocked`, `campaign_snapshot_not_frozen`, `campaign_summary_not_frozen`, `campaign_summary_request_closed`, `campaign_summary_version_mismatch`, `campaign_summary_already_recorded`, `campaign_ask_not_available`, `campaign_ask_open`, `campaign_ask_verifier_warning`, `campaign_ask_not_answered`, `campaign_ask_lesson_recorded`, `design_review_context_changed`, `design_verdict_already_recorded`, `design_integration_head_changed`, `design_integration_head_unavailable`, `design_membership_unavailable`, `design_finding_already_accepted`, `design_delivery_already_accepted` | State conflict, stale compare-and-set value, duplicate verdict/acceptance, or design blocker |
| `422` | `campaign_selector_invalid`, `campaign_start_invalid`, `campaign_start_in_future`, `campaign_finish_deadline_invalid`, `campaign_summary_path_unknown`, `campaign_summary_figure_unknown`, `campaign_summary_figure_mismatch`, `campaign_summary_size_invalid`, `campaign_summary_anchor_unknown`, `design_evidence_viewports_mismatch`, `design_acceptance_reason_required` | Schema, selector, timestamp, deadline, pace-figure, or design-evidence validation error |
