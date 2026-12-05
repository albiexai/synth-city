# Campaign pace summary: an agent's checked distillation of a finished campaign

**Status:** approved by the Director in conversation on 2026-12-05. Milestone: v4.4.3.

## 1. Intent

A finished campaign's retrospective holds the facts about its pace, but they are spread over three tabs (Overview → Size; Analysis → diagnosis, Reviews, Where the time went, Flow; Details → Friction), and the page never says what they mean together.

On 2026-12-05 the Supervisor wrote, by hand, a short table for the v4.4.2 campaign from its frozen snapshot and GitHub. It gave each finding its figure and its reading, for example "item size barely changes the time, so per-item overhead dominates", "the builders were the limit", or "only 52% passed review the first time". The Director found this the most useful view of the campaign and wants every retrospective to have one.

**The pace summary** is that table, written for each finished campaign by one of the team's agents and shown at the top of Overview. Every figure in it is checked against the frozen snapshot before it is stored, so the reader can trust the numbers at a glance and judge the readings as the agent's judgement.

## 2. Goals, non-goals, anti-goals

**Goals**
- Every campaign that finishes gets a request for a pace summary, sent automatically after the freeze.
- The summary is a short list of findings. Each finding has one or more quoted figures, a reading in Markdown, and optional links to the sections that hold the detail.
- **No wrong number reaches the page.** The controller refuses a submission whose quoted figures do not match the snapshot version the summary is pinned to, and names each mismatch so the agent can correct it and submit again.
- The Director can ask for a new summary, for example after a recompute.

**Non-goals**
- The controller does not call a model. All writing is done by a team agent through Mail, as the asks are today.
- No summary for live campaigns, and none before the freeze.
- No automatic action from the summary. It informs the Director and does not change charters, rosters or scopes.
- No new snapshot metrics. The summary reads what the frozen snapshot already records.

**Anti-goals**
- A summary that states a figure the snapshot does not hold, or holds as unknown, as if it were known.
- A summary that buries the facts it distils: each finding links to its detail.
- A second, competing list of "agents' views". The pace summary is a separate card, not another ask in the Agents' views list.

## 3. Constraints

- Use the existing finish and ask machinery (`campaign_finish_service.py`, `campaign_ask_service.py`): Mail requests to team agents, replies tied to a snapshot version, staleness against newer versions, and "Ask again".
- Follow the structured-submission precedent of the design-review verdict: `POST /campaign-design-reviews/{review_id}/verdict` (`api/v1/campaigns.py`), Mail-session authentication with `require_mail_session` and `require_session_slot`, idempotent on a same-content retry, and a refusal code per failure. The agent-facing tool is exposed through the MCP shim (`backend/mcp_shim/agent_mail_server.py`) and the tool catalog (`tool_catalog_schemas.json`).
- **Generic product behaviour.** Nothing about Synth City's own suites, roles or workflows may be hard-coded. The request and the checks work for any GitHub-based project and for teams without a Supervisor (#1572).
- The retrospective's rule holds: unknown is never shown as known, and coverage notes carry through.
- Agent text is rendered with `<MarkdownRenderer>`, as #1992 does for replies.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | A new ask kind. The agent replies in Mail with a Markdown table using an inline quoting format; the page parses the reply and flags mismatches. | Least code, but a wrong number stays stored and shown, flagged, until someone asks again, and parsing free Markdown is fragile. |
| **B (chosen)** | The request goes out through the ask machinery; the agent answers with a new structured tool. The controller checks every quoted figure on receipt and refuses mismatches. Only checked summaries are stored. | More work (a tool, a table, a read route), but no wrong number reaches the page and the structure is reliable. |
| C | Like A, with the controller parsing the Mail reply on receipt and sending an automatic correction message. | Catches errors early, but the agent can still leave it wrong, and it keeps the Markdown-parsing fragility. |

Writing the readings by fixed rules in the page (no agent) was also considered and rejected by the Director: it can only say what was anticipated, and the value is in campaign-specific reading.

## 5. Decisions

### 5.1 Author
- **The team's Supervisor when the team has a Supervisor binding at the time of the request; otherwise the Leader.** This uses the same rule the asks use today to decide whether a Supervisor can be asked.
- The page names the author (role and label), as the agent cards do.
- A request for "Ask again" goes to the same choice of author, evaluated at that time.

### 5.2 When it is requested
- **After the freeze**, pinned to the **final snapshot (version 1)**. It is not sent with the finish views (which are asked against the staged candidate, version 0) and does not hold up the freeze or its deadline.
- **Ask again**, available to the Director only (the same Director gate as Ask), pins the request to the **newest snapshot version** at that time, for example a Director recomputation (version 2 or later).
- One open request per campaign at a time. A new one supersedes an open one, which is closed without a reply, as with asks.

### 5.3 What the agent receives
The request message is a normal Mail request, readable by any harness, that carries:
- the campaign, its selector, and the snapshot version it is pinned to;
- the **catalog of quotable figures** for that version (§5.4), each with its path, value and coverage, and with unknown values marked unknown;
- the instructions: write 5 to 10 findings, most important first; each finding quotes at least one figure; readings are short and specific to this campaign; say so when coverage is partial; link to sections where helpful; no figure may be invented or derived by hand;
- how to submit (§5.5).

### 5.4 Quotable figures
- A figure is quoted by **path** into the frozen snapshot payload, for example `reviews.overall.first_pass_rate`, `item_time.bands[band=101-400].median_seconds`, `flow.queued.median_seconds`, or `friction.hand_merges.value`.
- **Array elements are addressed by a key field, never by index**, for example `band=`, `stage=`+`actor=`, or `name=`, so a path stays stable across versions.
- Only numeric and short enumerated values can be quoted (numbers, counts, rates, durations and coverage words). Free text, artifact lists and identifiers cannot be quoted.
- The controller builds the catalog from the snapshot with one function, used both for the request (§5.3) and for the check (§5.5), so the two cannot disagree.
- The agent may quote a figure with a unit conversion that the tool declares: durations given in seconds may be quoted as minutes or hours, and rates as percentages. The tool checks the converted value with a stated rounding tolerance: to the precision the agent wrote, half a unit of the last digit. The builder settles the exact rounding rule and documents it in the tool description.
- **Derived numbers** (for example "8 of 10", or a ratio of two figures) are allowed in a reading only if each input is quoted. The tool does not check arithmetic in prose, so the instructions tell the agent to put any number the reader must trust into a quoted figure.

### 5.5 The submission tool
- Tool: **`synth_city_submit_campaign_summary`**. Route: `POST /campaign-summaries/{request_id}` (the builder may choose the exact path), with Mail-session authentication.
- **Input:** `request_id`, `snapshot_version` (must equal the request's pinned version), and `findings`, a list of 1 to 12 items. Each item has:
  - `title`, plain text of at most 80 characters;
  - `figures`, a list of 1 to 6 `{path, value, unit}`;
  - `reading`, Markdown of at most about 1,200 characters;
  - `links`, an optional list of section anchors from a fixed list (`#campaign-size`, `#agents-views` and so on).
- **Checks, in order, each with its own refusal code:**
  - the request exists, is open and belongs to this campaign;
  - the caller's session is the requested author's member;
  - the snapshot version matches;
  - every path exists in the catalog;
  - no quoted figure is unknown;
  - every value matches within the tolerance;
  - the sizes are within limits;
  - the anchors are known.
- **A refusal for mismatched figures lists every failing figure** (path, the value given and the value recorded), so one correction round fixes them all.
- **On success:** the summary is stored, the request is closed as answered, and the response returns the stored summary.
- **Idempotency:** a retry with the same content returns the stored summary. A different submission to an answered request is refused (`campaign_summary_already_recorded`). The Director asks again for a new one.

### 5.6 Storage and read
- A new table for summaries holds:
  - campaign;
  - request (the Mail root);
  - snapshot version id and number;
  - author member, role and label at the time;
  - findings (JSON);
  - created at.
- It is immutable once stored.
- Request state (open, answered, closed) comes from the Mail request, as asks do. The builder may store it on the summary request row instead if that is simpler.
- The campaign page response (or a sibling read, the builder's choice) adds `pace_summary`:
  - the newest stored summary for the campaign, with its pinned version and whether it is **stale**. Stale means a newer snapshot version exists; the same rule and wording as `STALE_NOTICE` apply.
  - the state of any open request.
  - It reads the database only, never GitHub.

### 5.7 Page
- A **"Pace at a glance"** card on **Overview**, after the coverage line and before the tiles. On a page without tabs it is the first section after the coverage line.
- Each finding shows:
  - its title;
  - its figures as small labelled values, formatted as the rest of the page formats durations and rates;
  - its reading in Markdown;
  - its links.
- The card is marked **Judgement**, with the author named and "pinned to snapshot version N", as the agents' replies are. Stale summaries show the stale notice.
- **States:**
  - no request yet (a campaign finished before this feature): "No pace summary was requested for this campaign", plus Ask, for the Director;
  - requested: "Waiting for the Supervisor's / Leader's summary";
  - closed without a reply;
  - unavailable (read failed, with Retry).
- With a repository chosen, the card shows the campaign-wide summary with the note "The summary covers the whole campaign, not the chosen repository", as asks do.
- The pinned snapshot view (`/snapshots/...`) shows the summary pinned to that version if one exists, and otherwise nothing.

## 5.8 Settled after the builder check (Supervisor's calls, for the Director to check)
- **Supervisor authentication.** A team Supervisor is an external actor (`preset.supervisor_actor_id`). It authenticates with its bearer credential on `/external/agent-mail/*`, not with a slot-bound Mail session. Build **one service with two thin routes**:
  - the Mail-session route for the Leader, checked against the Leader slot's current member;
  - an external-actor route under `/external/agent-mail/` for the Supervisor, checked against the actor id recorded on the request.

  The request records which kind of author it addressed, and only that author may submit. The managed-run allowlist in the MCP shim is **not** widened (managed runs stay observe-and-report, a 2026-12-04 decision). A managed Supervisor run therefore cannot submit, and its request ends by the time limit below.
- **Delivery is guaranteed, not best-effort.** The freeze transaction records a durable "summary due" marker, and the finish poller sends the request and retries until it is sent. A Mail failure never blocks or rolls back the freeze. Campaigns that finished before this feature are **not** backfilled: their page shows "No pace summary was requested", and the Director can Ask.
- **An author that is not running.** An open request waits up to **24 hours**, then is closed without a reply. The page shows "Closed without a reply" with Ask again for the Director. The usual nudges apply when the author is running. Nobody is prompted to start an agent.
- **No author available** (no Supervisor binding and no Leader member). No request is recorded. The page shows "No author was available for a pace summary", with Ask for the Director, which is refused with `campaign_ask_role_unavailable` while that is still true. Ask again uses the same rule.
- **The pinned snapshot view.** A summary request counts as a reference for `read_pinned_snapshot`, exactly as a campaign ask does, so "pinned to snapshot version N" links to a page that loads. Versions that nothing references stay unreadable, as today.

## 6. Left to the builder
- Exact route paths, table and column names, and the migration.
- How request state is stored: Mail root only, or a request row.
- The exact rounding rule for converted units, documented in the tool description.
- Which snapshot fields enter the catalog, as long as it covers at least: `flow.merges`, `flow.days[].merges`, `flow.queued.*`, `item_time.bands[].*`, `time_went.groups.*`, `time_went.stages[].share_seconds` and `wall_seconds`, `time_went.unaccounted_seconds`, `bottlenecks.whole_campaign.stages[].share` and `median_seconds`, `reviews.overall.*` and `reviews.by_size[].*` (numeric), `friction.*.value`, `size.lines.*` and `size.files.*`, and the CI section's numeric fields.
- Splitting into PRs. A natural split is three PRs, each reviewable on its own:
  1. catalog and check;
  2. request, tool and storage;
  3. page.

## 7. Tests (the minimum that proves the design)
- Catalog:
  - paths address array elements by key;
  - unknown values are marked unknown;
  - the same catalog is used for the request and the check.
- Tool:
  - each refusal code;
  - a mismatch refusal lists every failing figure;
  - converted units pass within tolerance and fail outside it;
  - the wrong author is refused;
  - a version mismatch is refused;
  - an idempotent retry returns the stored summary;
  - a second, different submission is refused.
- Flow:
  - the freeze sends one request, to the Supervisor when bound and otherwise to the Leader;
  - Ask again pins the newest version and supersedes an open request;
  - a summary turns stale after a recompute.
- Page:
  - each state;
  - Markdown rendering;
  - stale notice;
  - repository note;
  - no horizontal overflow at 390 px.
- One end-to-end test on a seeded finished campaign: request, a submission refused for a mismatch, a corrected submission, and the card rendered.
