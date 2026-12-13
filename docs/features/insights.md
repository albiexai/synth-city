# Insights (Retrospectives & Audit)

**Insights** (`/insights`) brings together campaign retrospectives and the factory's audit ledger under two tabs:

- **Retrospectives** (`/insights/retrospectives`, default when opening `/insights`) — live and frozen campaign scorecards, bottlenecks, CI timing, Director asks, lessons, and pace summaries.
- **Audit log** (`/insights/audit`, legacy `/audit` redirects here preserving query parameters and hashes) — safe delivery metrics, repeated agent refusal summaries, and Director-protected audit events.

## Retrospectives List

`/insights/retrospectives` lists every team's campaigns from recorded local data and cached snapshots without making live GitHub calls.

### Filters and Grouping

| Control | Options |
| --- | --- |
| **Repository** | All repositories or one watched repository scope |
| **Team** | All teams or one team |
| **Status** | **Live and finished** (default), **Live**, or **Finished** |
| **Group by** | **Team** (default), **Repository**, or **No grouping** |

Each campaign row shows the **Campaign** selector and start/finish date, **Status** (`Live`, `Finishing`, or `Finished`), **Merged / in scope** counts, and **Repositories (issues)** with the snapshot cutoff timestamp. Any unrecorded value is shown explicitly as *unknown* with its reason — *unknown* never means zero.

### Starting and Adjusting Campaigns

When one or more teams have no live or finishing campaign, a Director can click **Start a campaign** (choosing **Team to start** when multiple teams are eligible):

1. Select or enter the **GitHub selector** (`milestone:title` or `label:name`).
2. Choose **Start time (local)** (at or before now), or click **Use the team's first dispatch** when offered for the primary selector.
3. Type **`START`** to confirm and submit (`POST /api/v1/agent-teams/{preset_id}/campaign` with the Director key; with sign-in on, a Director assigned to the team or the emergency key).

On an active campaign (either in the list or in the campaign header), Directors can adjust the start timestamp via compare-and-set (`PATCH /api/v1/agent-teams/{preset_id}/campaign/start`).

## Campaign Retrospective Page

Clicking a campaign opens `/insights/retrospectives/:campaignId`. Live and finishing campaigns read from the campaign snapshot service and its short cache; finished campaigns read their latest frozen snapshot version without rebuilding from GitHub.

### Header and Repository Picker

- **Header metadata:** Campaign selector, status badge, team name, start/finish timestamps, snapshot timestamp, and — on frozen whole-campaign views — **Snapshot version** and **Calculation version**.
- **Repository picker:** Multi-repository campaigns show a repository selector (`?repository=owner/name`) that recalculates member-based sections for that single repository. Team-wide figures (such as cost, Agent Mail counts, team size, model/harness/member changes, and rate-limited time) remain campaign-wide and are noted accordingly. Finished campaigns store campaign-wide frozen snapshots only; choose **All repositories** to view a finished campaign's frozen snapshot.
- **Refresh:** Refreshes the snapshot, asks, pace summary, and verifier roster.

### Tabs and Attention Indicators

The campaign page uses four tabs stored in `?tab=` (`overview`, `analysis`, `quality`, `lessons`; legacy `?tab=details` opens **Quality**). An amber indicator dot marks tabs that need attention:

- **Analysis:** One or more whole-campaign bottlenecks rank above thresholds (shown on live/finishing and pinned views; omitted on frozen whole-campaign views).
- **Quality:** At least one check has flaky heads (`flaky_heads > 0`).
- **Lessons:** An ask is still open (`status: "open"`) or answered without a recorded lesson yet.

#### Overview

- **Finish prompt & finishing status:** When every member issue is merged, closed, deferred, or superseded on an active campaign, a **Ready to finish** banner prompts the Director to finish the campaign. While `finishing`, a status panel lists when the final snapshot was taken, which finish views have been received, and the freeze deadline.
- **Coverage line:** Summarizes recorded measure coverage (`full`, `partial`, `not recorded`, or `unknown`) with an expandable note explaining any recorder that started mid-campaign or was unavailable.
- **Pace at a glance (finished campaigns):** Shows the Supervisor's or Leader's verified retrospective judgement (`GET /api/v1/agent-teams/campaigns/{campaign_id}/pace-summary`), pinned to a specific frozen snapshot version. Each finding quotes catalog-verified figures (with coverage, sample size `n`, and expandable **Figure paths**) and links directly to the relevant detail tab/section. Directors with a stored key (with sign-in on, a Director assigned to the team) can click **Ask** or **Ask again** to request a fresh pace summary pinned to the latest frozen version.
- **Headline tiles:**
  - **Merged against scope** (with deferred and closed-without-delivery counts)
  - **Item time, dispatch to merge** (by size band)
  - **Cost so far (API-equivalent)** (covering readable Claude Code and Codex CLI sessions)
  - **Hand merges** (PRs merged outside Synth City)
  - **Waits on a decision** (count, total duration, median, and longest)
  - **Tests** (test-count growth and slowest required suite CI trend, when suite growth is recorded)
- **Size:** Lines/files changed, PR counts, Agent Mail volume, team size, and model/harness/member changes.

#### Analysis

- **Top bottlenecks** (`#campaign-bottlenecks`, live/finishing and pinned views): Ranks whole-campaign waiting and process stages meeting thresholds (5+ distinct issues and 10%+ share — up to 3 full cards plus an "Also above the thresholds" summary line), with **Copy evidence**, settings/CI links, and Director **Ask** buttons on live/finishing views (settings/CI links and **Ask** buttons are omitted on pinned views). This UI section does not display the `Last 4 hours` window, starter diagnosis rules, or fix levers — it neither names a kind of fix nor applies any changes.
- **Review rounds and first-pass acceptance** (`#review-rounds`): First-pass acceptance rates, review round counts, and blocking causes.
- **Where the time went** (`#where-the-time-went`): Shared stage credit breakdown across active, waiting, and process stages with actor labels.
- **Flow** (`#campaign-flow`): Daily merges (for campaigns under 3 weeks) or weekly merges (for longer campaigns), shaded paused spans, queued-time split (at limit, below limit, paused, unknown), and applied configuration change markers.
- **By repository** (`#campaign-repositories`, multi-repository campaign-wide views): Per-repository delivery and timing breakdown.

#### Quality

- **CI** (`#campaign-ci`): Summary of **Observed check runs** (or **Observed check runs and commit statuses**), **CI share of item time**, **Slowest required check**, **Flakiest check**, and the **All CI checks ›** link to `/insights/retrospectives/:campaignId/ci`. The dedicated CI detail page displays **Queue under load**, suite/test growth, per-check timings (grouping non-required checks by workflow file with runner and median queue timings), and **Reruns and flaky heads**, preserving `?repository=` and highlighting `?check=` when navigated from a bottleneck card. *(Pinned snapshot views render CI detail inline under `#campaign-ci-detail` titled **CI checks** instead of linking out.)*
- **Friction** (`#campaign-friction`): **Hand merges**, **Waits on decisions** (count, total, median, longest), **GitHub rate limit time**, **Synth City errors that blocked an agent**, and **Pull requests merged outside the policy**.
- **Design reviews** (campaign-wide view): Recorded independent design review verdicts and notes.

#### Lessons

- **Agents' views** (`#agents-views`): Lists Director and finish asks sent via Agent Mail (`GET /api/v1/agent-teams/campaigns/{campaign_id}/asks`).
  - On a **live or finishing** campaign with a stored Director key (with sign-in on, a Director assigned to the team or the emergency key), Directors can ask the **Leader**, the bound **Supervisor**, or an eligible **verifier**. Creating an ask (`POST /api/v1/agent-teams/campaigns/{campaign_id}/asks`) saves the current snapshot as a pinned version without freezing the campaign, sends the role question plus an optional Director question (up to 2,000 characters), and shows the reply as judgement alongside a link to the pinned snapshot.
  - Once an ask is answered (before the campaign freezes), a Director can click **Record a lesson** (`POST /api/v1/agent-teams/campaigns/{campaign_id}/asks/{request_id}/lesson`, up to 2,000 characters). Each lesson is recorded once, stays immutable, and is carried into the frozen campaign's lessons.
- **Frozen Lessons (`#campaign-lessons`):** Displays **Applied changes** (with change and timing coverage), **Unacted suggestions**, and a count link (`N of M finish views received before the freeze`) pointing to `#agents-views` on frozen whole-campaign views (or renders the finish view bodies directly inline on pinned snapshot views).

### Finishing, Freezing, Recomputing, and Pinned Versions

**Team Director** below means the Director key with sign-in off, or a Director assigned to the team or the emergency key with sign-in on.

| Action | Availability | What it does |
| --- | --- | --- |
| **Finish campaign…** | Active campaign (whole-campaign view, Team Director) | Previews open issues and any design review blockers (allowing Director acceptance of eligible findings or deliveries with a reason). Confirming via **Finish campaign** (which submits `confirm: "FINISH"`) takes an immutable staged snapshot (version `0`), transitions to `finishing`, and asks eligible roles for finish views. Auto-freezes to version `1` once all finish views are answered, at the deadline (default 2 hours), or when no live team sessions remain. |
| **Freeze now…** | Finishing campaign (whole-campaign view, Team Director) | Immediately seals any pending finish views, publishes frozen snapshot version `1`, marks the campaign `finished`, and enqueues the pace summary request. |
| **Recompute…** | Finished campaign (whole-campaign view, Team Director) | Saves a new frozen snapshot version alongside earlier versions (`POST /api/v1/agent-teams/campaigns/{campaign_id}/snapshot/recompute`) without overwriting older versions. |
| **Pinned snapshot** | Any `?version=<versionId>` link | Opens `/insights/retrospectives/:campaignId?version=:versionId` (`GET /api/v1/factory/campaigns/{campaign_id}/snapshot/versions/{version_id}`), displaying the exact historical snapshot referenced by an ask or pace summary across the same four tabs. |

## Audit Log

`/insights/audit` displays observational delivery metrics alongside the Director-protected audit ledger. See the [Factory Audit & Metrics guide](/guide/factory-audit-and-metrics) for full metric definitions and coverage semantics.

### Filters

- **Team** and **Repository:** Populated from `GET /api/v1/factory/context-keys` once unlocked. Current teams and repositories appear first alphabetically; deleted resources remain selectable with their deletion date (`name (deleted 12 Oct)`). Raw internal context keys are hidden in the filter controls (they appear only inside each event's expandable **Technical detail** drawer).
- **Window:** **Last 7 days** (default), **Last 30 days**, or **Since recording started** (from the installation's `instrumentation_start` marker, falling back to 30 days before the first metrics load).
- **Campaign configuration changes:** Navigating from a campaign flow marker (`?campaignTeam=<id>&campaignFrom=<iso>&campaignTo=<iso>`) narrows the event list to configuration changes within that campaign window, with a **Show all events** reset button.

### Sections

1. **Delivery in this window (no Director key):** Loads from `GET /api/v1/factory/metrics` without requiring the Director key. With sign-in on, it needs a signed-in user. Displays the coverage summary sentence and headline cards (each with a `?` help toggle).
2. **Needs a look (this window) (Director key or sign-in required):** Scans up to 5 pages of 100 newest request events (`500` events max, noting when truncated) to group refused agent requests by member and work item. Repeated refusals are called out as likely factory defects rather than agent mistakes, with **Open …** (to the work item) and **Show events** (filtering the Audit events list to that item's refusals) buttons.
3. **Audit events (Director key or sign-in required):** Paginated (`25` events per page, **Previous page** / **Next page**) activity feed backed by `GET /api/v1/factory/audit-events`. With sign-in on, the page uses your signed-in session instead of the key, and a member must filter by a team. When neither a session nor a Director key is available, this section and **Needs a look** show a **Locked** state with **Unlock events** / **Unlock** buttons while safe delivery metrics stay usable. Agents cannot read audit events.
4. **All metrics (technical) (public read):** Collapsible panel at the bottom of the page below **Audit events** showing the requested window, filter scope, instrumentation start, available interval, missing intervals, counting unit note, and the full metric table (value, samples, unknown, excluded, coverage, and footnotes).

## Related Documentation

- [Campaigns API](/api/campaigns)
- [Factory API](/api/factory)
- [Factory Audit & Metrics Guide](/guide/factory-audit-and-metrics)
