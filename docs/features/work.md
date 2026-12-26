# Work

Open **Work** (`/work`) to browse mixed-team work items and inspect individual attempts (`/work/<work_item_id>`).

## Filters and campaign scope

Team, repository scope, harness and category filters are carried in the URL and remembered across visits. The saved native harness preference and active local project do not select factory work. Work's harness filter matches the item's configured assigned owner; items without an owner stay unassigned.

- **Campaign scope selector:** when a team has a live campaign, Work lets you toggle between **This campaign** (scoped to the active campaign selector) and **All time**.
- **States and counts:** counts cover the complete filtered set across **Needs attention**, **In progress**, **Needs review**, **Queued**, **Finished**, **Split**, **Waiting**, **Deferred**, and **Unknown**. Rows keep distinct work-item and scope identities even when two teams watch the same GitHub issue. When ready issues sit in milestones with no watching team, Work displays a milestone waiting notice.

- **Why work waits:** the state column and the not-started list name what the work waits for, with a link to each issue. A blocker in a repository that you may not see has no name and no link. Several blockers read "Waiting for #12, #14 and 3 more"; **3 more** opens the rest in place, and the detail view lists all.
- **Dependency problems:** a filter for work that needs a person because of a dependency. **And N more** on [Overview](/features/dashboard) opens it for all time, together with the not-started issues of the live campaign. Remove its chip to see all work again.

## Work detail

Select a row to open its detail view (`/work/<work_item_id>`), which shows:

- Raw tracking status, display category (including **Split**, **Waiting**, and **Deferred**), phase, owner, approver, and repository/PR context. Updated time is a record observation, not a heartbeat; finished is tracking state and attention after an operator stop does not establish process termination or a delivery outcome.
- **Plan effort and refusals:** the repository scope's effort limit, the approved plan estimate, and any plan-refusal notice (such as `plan_estimate_exceeds_limit`).
- **Required CI unreadable notice:** shown when Synth City could not read required GitHub check runs for the current PR head.
- **First-plan path comparison:** compares changed PR paths against the approved first plan, grouped into **In scope**, **Approved companions**, and **Outside scope**.
- **Difficulty provenance:** shows the effective difficulty tier and its authenticated source (Director, Supervisor, Leader, or direct GitHub label).

## Remedies and retries

Basic details need no operator credential. Protected revision history and retry retain server authority checks and the per-tab Director key flow (`X-Synth-City-Operator-Token`). Eligibility describes state, not permission. Unknown recovery actions link to the existing recovery surface.

Retry always requires explicit destructive confirmation (including when a Director key is stored in the tab) and renewed authorization after a denial. One confirmation permits one mutation; navigating away retires pending authorization and stale results. Retry can discard PR, handoff and attempt markers. A leased workspace defers re-dispatch until normal owner release; reset-to-pending and deferred responses do not prove a new dispatch. The server rechecks current principal and eligibility on every call.

## Live session and Mail context links

A verified Bridge link opens read-only terminal context only after a unique current team/slot/member/MCP-session match; otherwise use filtered inspection. Mail context navigation reads relevant messages without checking an agent inbox or acknowledging requests. An offline launch hint may identify the Leader rather than the owner; use the indicated slot's reviewed manual launch plan. Opening navigation never launches an agent or approves work.

## Refresh and caching behavior

Visible observations refresh periodically. Selecting **Load more** pauses background refresh for the list so older rows, cursor, scroll and focus stay stable; a detail or action refresh may mark the list stale instead of replacing older pages. Use **Refresh from start** or change filters to restart pagination. A failed background refresh keeps previously loaded data labeled as stale/error rather than converting the factory to empty. Explicit **Refresh from start** clears loaded pages and the cursor before requesting the first page; if that request fails, previous pages are not restored.

Identical Work list, cursor and detail reads share one computation per server process and verified caller visibility (Overview, campaigns list/health, and the ordinary human-actions panel use the same policy). A result can be reused for up to five seconds from the start of its read, which also bounds reuse after a write. Clients can send the previous `ETag` as `If-None-Match` and receive a bodyless `304` when the representation is unchanged. Template-bearing human-actions reads always observe fresh state for operator decision gates.

See [Repositories](/features/repositories), [Teams](/features/agent-teams), [Live sessions](/features/agent-bridge), [Agent Mail](/features/agent-mail) and the [Factory API](/api/factory). Human PR review remains separate from agent plan approval and operator interventions.
