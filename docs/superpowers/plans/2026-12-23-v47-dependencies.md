# v4.7: the exact count, dependencies and the chain view — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan item by item. Steps use checkbox (`- [ ]`) syntax. Each item below is one factory work item and one PR into `release/v4.7`.

**Goal:** The Overview always shows how much of a campaign is left. An issue with a "blocked by" link starts only when its blockers are delivered, with no person or Leader keeping a list. A Director can see the chain.

**Architecture:** One job reads each campaign repository and stores the last complete reading. One partition turns it into the count for every page. The poll reads the complete ready list and the links, and stores a hold on each waiting item that must wait. The start reads its own issue again, and the prepared workspace is checked with local git. One resolver holds the done rules, and the poll, the start, the count job, the chain view and the upgrade check all use it.

**Tech Stack:** FastAPI, async SQLAlchemy, SQLite with compat migrations in `backend/app/database.py`, GitHub REST and GraphQL through `app/services/github_client.py`, pytest, React 19 + Vite, Playwright.

**Spec:** `docs/superpowers/specs/2026-12-23-v47-dependencies-and-progress-design.md` (approved). It is fixed. Issues: #2621 (C items), #2142 (D and V items).

**Not in this plan:** splits in one action (#1287, v4.8). Add no table, column, state, reason or parameter for them. Done rule 1 of the spec does not exist in v4.7.

Backend paths below are relative to `backend/`. Line numbers are those of v4.6.1; earlier items move them, so find the named function.

## Global Constraints

- One PR per item into `release/v4.7`. Target 150–400 changed lines with tests. At 1,000 lines the builder stops and asks for a split at a task boundary.
- Tests first. Each item names its tests and what they prove. **Removal probe:** for each named guard, delete the guard, run its test, see it fail, put it back. Delete the guard; do not replace it with a default. Put the probe results in the PR.
- A hold decision never uses a stored campaign reading, a cache without the exact commit SHAs, or an old poll. An unknown is a hold with a reason. It is never "no links" and never "done".
- Finishing a campaign (`campaign_finish_service._observe`, `:58`) and the retrospective coverage rules keep their own reads and rules.
- New columns: the compat loop in `app/database.py:1445-1463` **and** the PostgreSQL `ADD COLUMN IF NOT EXISTS` block (`:1727-1771`). New tables: `create_all`. One-off backfills: a row in `deck_compat_migrations`. An older controller must still open the database, so new columns are nullable or have a server default.
- New read routes need an entry in `app/api/v1/read_authority.py`, new write routes in `app/api/v1/route_authority.py`. The tests in `tests/users/` enforce it.
- Released clients: existing fields keep their meaning and type. New facts go in new optional fields with `exclude_if` when absent. **Do not add a value to an existing `code`, `kind` or `category` list that a client reads**, except where an item says so.
- No GitHub request inside a database transaction or while a writer lock is held.
- Text from GitHub (titles, repository names) is data. The web app renders it as text.
- Logs never contain a request object, a token or a raw GitHub error.

## Shared names

Every item uses these names.

```python
IssueKey = tuple[str, int]          # ("owner/name" in lower case, number); exists in campaign_progress_service.py:13

HoldReason = Literal[
    "blocked",                      # an undone blocker, by rule 2 or an open issue under rule 5
    "merge_not_in_base",            # delivered, but not in the code this item starts from
    "merge_unproven",               # delivered, but no merge commit could be read or compared
    "blocker_reopened",             # delivered by this factory, then opened again
    "blocker_cancelled",            # closed as not planned or as a duplicate
    "blocker_unknown",              # fewer links than the count, or an unreadable blocker
    "links_unread",                 # the links of this item could not be read
    "cycle",
]
```

If an item has several reasons, the item-level reason is the first of: `cycle`, `links_unread`, `blocker_unknown`, `blocker_cancelled`, `blocker_reopened`, `merge_unproven`, `merge_not_in_base`, `blocked`. The details keep every blocker with its own reason.

| Reason | Text | Who acts |
|---|---|---|
| `blocked` | "Waiting for #123" | nobody |
| `merge_not_in_base` | "#123 is merged, but not in `<branch>`" | attention |
| `merge_unproven` | "The merge of #123 cannot be proven" | attention |
| `blocker_reopened` | "#123 was reopened" | attention |
| `blocker_cancelled` | "#123 was cancelled. Remove or replace the link" | attention |
| `blocker_unknown` | "Blocked by an issue that cannot be read" | attention |
| `links_unread` | "Links not read" | health finding |
| `cycle` | "Waits in a circle: #1, #2, #3" | attention, once per cycle |

For a blocker in another repository the text uses `owner/name#123` for a reader who may see it, and "Waiting for an issue in another repository" for everyone else (D15).

The attention list has two more reasons, which hold nothing themselves: `label_missing` (D14) and `dependency_done` (D12).

## Review Focus

1. A blocker merges, the poll says "free", then the base branch is moved back before the workspace is prepared. The item must not start. (D11)
2. A page change during the ready list hides an issue for one poll. Its item must not be withdrawn. (D3, D8)
3. GraphQL answers HTTP 200 with a rate-limit error. Items with links wait, items without links start, and no other GraphQL user keeps sending. (D1, D2, D10)
4. The brief reaches the agent and the controller stops before the next commit. The item must count as started. (D7)
5. A held item had a prepared workspace. Its builder and workspace must be free after the poll. (D7, D9)
6. A blocker was merged into another branch and then closed as completed by the factory. It must not be done by rule 4. (D5)
7. One of two repositories has never been read. No released client may say that no work remains. (C3, K1)
8. A held item loses its label, or its issue is closed, while its team is paused. It must be withdrawn. (D3, D8)
9. An item that was retried carries an old "waiting" mark. It must not start after the upgrade. (D12)

## Item map

| Id | Title | Depends on | Lines | Team |
|---|---|---|---|---|
| C1 | Store the last complete campaign reading | — | 350 | main |
| C2 | One job reads campaigns, with a budget | C1 | 400 | main |
| C3 | One partition for the count | C2 | 400 | main |
| C4 | The Work page uses the same count | C3 | 300 | main |
| C5 | Show the count and its notes on the web | C4 | 300 | main |
| D1 | GraphQL has its own rate limit | — | 250 | main |
| D2 | Read and store "blocked by" links | D1 | 380 | main |
| D3 | Read the complete ready list | — | 370 | main |
| D4 | Keep the merge commit with each delivery | — | 320 | main |
| D5 | The done rules | D2, D4 | 430 | main |
| D6 | Read the links of the whole campaign | C2, D2 | 250 | main |
| D7 | The "started" moment and the release of unstarted attempts | — | 310 | main |
| D8 | Removing the ready label withdraws quietly | D3, D7 | 370 | main |
| D9 | Hold waiting items in the poll | D5, D8 | 420 | main |
| D10 | Read the issue again before the start | D9 | 360 | main |
| D11 | Check the prepared workspace | D10 | 330 | main |
| D12 | The existing "waiting" and "split" marks | D11, D14 | 380 | main |
| D13 | Leaders stop keeping a dependency list | D12 | 250 | main |
| D14 | Cycles, attention and health findings | D6, D9 | 430 | main |
| D15 | Reasons in the Work API | C4, D14 | 300 | main |
| D16 | Reasons in the Work table and the attention list | C5, D15 | 300 | main |
| V1 | Static mockup of the chain view (**Director approval**) | — | 250 | main |
| V2 | Compute the chain | D5 | 400 | main |
| V3 | The chain API | D15, V2 | 300 | main |
| V4 | The chain view: graph, strip and problems | D16, V1 (approved), V3 | 400 | main |
| V5 | The chain view: selection, fold, phone and browser tests | V4 | 400 | main |
| U1 | Checks before upgrading and before going back | D12 | 400 | main |
| K1 | Released clients read the new responses | C4, D15 | 200 | clients |
| T1 | The end-to-end trial | D13, D16, U1, V5 | 350 | main |

**Critical path:** D1 → D2 → D5 → D9 → D14 → D15 → D16 → V4 → V5 → T1 (10 items). V3 runs beside D16 and must be ready before V4. D8 (after D3 and D7) must be ready before D9, and D6 (after C1, C2 and D2) before D14. The second path is D9 → D10 → D11 → D12 → U1/D13 → T1; it must not wait behind the view. D12 also needs D14, which runs beside D10 and D11.

If the chain view leaves v4.7, drop V1–V5. T1 then depends on D13, D16 and U1.

### Items that touch the same files

| File | Items, in this order |
|---|---|
| `github_dispatch_service.py` | D7, D8, D9, D10, D11, D12, D13 — **strictly one after another** |
| `github_watcher_service.py` | C2 (`:562-569`), D3 (`:450-520`, `:710`), D8, D9 (both after the admission commit) — C2 changes a separate function and may run beside D3 |
| `dependency_hold_service.py` | D9, D10, D11, D12, and D14 beside D10 and D11 — separate functions; the later PR rebases |
| `dependency_rules.py`, `dependency_facts.py` | D5, D14 (`find_cycles`) |
| `agent_team_summary_service.py` | D14, D12 |
| `github_dispatch_scheduler.py` | D3 only |
| `github_client.py` | C1, D1, D2, D3, D5 (one annotation) — separate methods; the later PR rebases |
| `agent_team_campaign_service.py` | C1, C2, C3, D6, D9 (queue order) — sequential |
| `factory_projection_service.py` | C4, D9 (owner queue), D15 — sequential |
| `models/database.py`, `app/database.py` | C1, D2, D7, D9 — small additions; the later PR rebases |
| `models/factory_schemas.py`, `frontend/src/types/*` | C3, C4, C5, D14, D15, D16, V3 |
| `operations_health_service.py` | D1, D3, D11, D14 — one new constant each |
| `factory_audit_service.py`, `github_verification_service.py` | D4 only |
| `WorkPage.tsx`, `WorkResults.tsx` | C5, D16, V4, V5 — sequential |
| `main.py` (C2), `route_authority.py` and `supervisor_caller.py` (D12), `read_authority.py` (V3) | one line each; the sign-in and conversation plans change them too, so rebase |

**Can run in parallel at the start:** C1, D1, D3, D4, D7, V1. With two builders, one takes the C items and the views, the other the D items. C1–C5 are useful without any D item.

---

# The exact count (#2621)

## C1: Store the last complete campaign reading

**Depends on:** nothing.

**Files**
- Modify: `app/services/github_client.py` — beside `list_label_issues` (`:431`); `_campaign_list` (`:340`) raises `GithubCampaignPaginationError("bound exceeded")` after `MAX_LIST_PAGES` (`:56`, 10 pages of 100)
- Modify: `app/models/database.py` — a table after `GithubMilestoneWait` (`:521`)
- Create: `app/services/campaign_reading_service.py`
- Test: `tests/agent_teams/test_campaign_reading.py`; extend `test_github_client.py`

**Schema** `campaign_backlog_readings`: `id`; `scope_id` FK `team_github_scopes.id` ON DELETE CASCADE; `campaign_key` int not null, the campaign id, or `0` for a team without a campaign record; **unique `(scope_id, campaign_key)`**, so that a finished campaign keeps its last reading when the next one starts; `repository` (lower case); `selector`; `issues` JSON, nullable; `observed_at` nullable (start time of the complete reading); `attempted_at`; `outcome` (`complete`, `failed`, `not_found`, `too_large`); `missing` nullable text.

One stored issue: `{number, title, state, state_reason, labels, milestone, total_blocked_by}`. `total_blocked_by` is `null` when GitHub did not send it.

**Interfaces**

```python
@dataclass(frozen=True)
class ReadingTarget:
    scope_id: int; campaign_id: int | None; owner: str; repo: str
    selector: str            # canonical: "label:x", "milestone:y", or "parent:<n>" for a team that only has a parent issue
    parent_number: int | None

@dataclass(frozen=True)
class ReadingResult:
    outcome: Literal["complete", "failed", "not_found", "too_large"]
    issues: tuple[StoredIssue, ...] | None
    missing: str | None      # "milestone 'v4.7'" or "label 'x'"

async def read_target(client, target: ReadingTarget) -> ReadingResult
async def store_result(db, target, result, *, started_at: datetime) -> bool
async def load_readings(db, targets) -> dict[tuple[int, int], StoredReading]   # (scope_id, campaign_key)
```

- `read_target` moves the parsing out of `AgentTeamCampaignService._read_backlog` and `_milestone_backlog` (`agent_team_campaign_service.py:137-189`) without changing what is selected: pull requests out, the parent issue out, `selector.excludes` respected.
- **A label must exist.** Add `async def label_exists(self, owner, repo, name) -> bool` (`GET /repos/{owner}/{repo}/labels/{name}`, the name percent-encoded with `safe=""`; 404 → `False`; the answer's `name` must equal the requested one without regard to case). Check it before the issue list. A 404 for the repository is `failed`, not `not_found`: on a 404 the existing repository read decides which one it is.
- A milestone title that matches none is `not_found`. A title that matches two is `failed`.
- "bound exceeded" is `too_large`. Every other pagination error is `failed`.
- `store_result` for `complete` writes only when `observed_at IS NULL OR observed_at < :started_at` **or** the stored repository or selector is different. The comparison is in the `WHERE` of the upsert, not in Python. The other outcomes change only `attempted_at`, `outcome` and `missing`, and only when `attempted_at` is older; they keep `issues`. When the target changed, they also clear `issues` and `observed_at`.
- `load_readings` returns a reading only when repository **and** selector equal the target's.

**Tests to write first**
- `test_complete_reading_survives_a_new_service_object`: the restart case.
- `test_older_reading_never_replaces_a_newer_one`: two readings finish in reverse order.
- `test_reading_for_another_selector_or_repository_is_never_returned` (parametrized).
- `test_failed_reading_keeps_the_issues`, `test_missing_milestone_is_named`, `test_renamed_label_is_not_an_empty_campaign`, `test_unreadable_repository_is_failed_not_missing`.
- `test_more_than_1000_issues_is_too_large`: the eleventh page is never requested.
- `test_missing_total_blocked_by_is_stored_as_unknown`.

**Removal probes:** the newer-only `WHERE`; the selector match in `load_readings`; the label check.

**Must not change:** `campaign_record_service.members` (`:334`), which finish and snapshots use; the output of the Overview (nothing reads the table yet).

- [ ] Write the tests, see them fail, implement, run `pytest tests/agent_teams/test_campaign_reading.py tests/agent_teams/test_github_client.py -q`
- [ ] Commit `feat(campaign): store the last complete reading`

## C2: One job reads campaigns, with a budget

**Depends on:** C1.

**Files**
- Create: `app/services/campaign_reading_job.py`
- Modify: `app/main.py` — enter the job beside `campaign_finish_poller()`, **only when `settings.test_instance` is off**
- Modify: `app/services/agent_team_campaign_service.py` — remove `_cache`, `_fresh_observations`, `_expires_at` and the read in `refresh_scope` (`:191-241`); keep the call of `campaign_upgrade_service.resolve_pending` as `resolve_upgrade_campaign(db, scope, client)`
- Modify: `app/services/github_watcher_service.py:562-569` — call only `resolve_upgrade_campaign`
- Modify: `app/services/test_instance_campaign_service.py:49-60` — drive `poll_once` of the job with the offline client; `app/services/github_offline.py` — the offline client answers `label_exists`
- Test: `tests/agent_teams/test_campaign_reading_job.py`; adapt `test_agent_team_campaign.py`, `test_test_instance_campaign.py`

**Interfaces**
- `class CampaignReadingJob: async def poll_once(self, *, client, sessions) -> None` and `@asynccontextmanager async def poller()`, shaped like `campaign_finish_service.poll_once` and `poller` (`:340`, `:355`).
- Targets: every scope of a team whose campaign is `active` or `finishing`, **whatever `scope.enabled`, `autonomy_enabled` and `dispatch_paused` say**. Teams without a campaign record but with a milestone or a parent issue keep today's reading; they are read under the same rule as today (scope enabled and autonomy on), so an idle factory gets no new requests.
- Two scopes with the same repository and selector share one request and get one result each.
- A target is due when `attempted_at` is older than `github_dispatch_interval_seconds`. Oldest first. One reading at a time. Per reading: 30 seconds.

**Request budget**
- `CAMPAIGN_READING_REQUESTS_PER_HOUR = 600` and `CAMPAIGN_READING_RESERVE = 1000` are constants, not settings.
- The job counts its own requests in a sliding hour. Before a reading it needs the cost of the previous one for that target (1 for the first page, up to 12). If the budget is spent, or the observed remaining REST quota is below the reserve, the reading waits. That is not a failed reading and writes nothing.
- Add `GithubRateLimitService.remaining(authorization) -> int | None` (`github_rate_limit_service.py:199` has the data). Unknown does not block the first reading.
- `GithubRateLimited` ends the round. It keeps the stored readings.

**Age:** `backlog_stale` becomes true after **three** intervals, from the wall-clock `observed_at`. Today it is one interval of a monotonic clock (`:347`).

**Tests to write first**
- `test_reads_while_autonomy_is_off`, `test_reads_while_the_repository_is_disabled`, `test_reads_while_finishing`, `test_finished_campaign_is_not_read`.
- `test_poll_makes_no_campaign_request`: a poll with a counting client.
- `test_poll_still_resolves_the_campaign_of_an_upgraded_team`.
- `test_one_failing_scope_does_not_stop_the_others`.
- `test_budget_spent_waits_and_keeps_the_reading`, `test_low_quota_leaves_the_reserve`, `test_shared_selector_is_read_once`.
- `test_scope_changed_during_the_read_stores_nothing`: the target is loaded again before the write.
- `test_test_instance_reads_offline_and_opens_no_socket`.

**Removal probes:** the reserve; the second target check before the write.

**Must not change:** `_observe` in `campaign_finish_service.py`; how campaign health and snapshots read.

- [ ] Write the tests, see them fail, implement, run the whole `tests/agent_teams` directory
- [ ] Commit `feat(campaign): read campaigns in their own job`

## C3: One partition for the count

**Depends on:** C2.

**Files**
- Create: `app/services/campaign_partition.py`
- Modify: `app/services/agent_team_campaign_service.py:243-362` (`summary`)
- Modify: `app/services/campaign_snapshot_service.py:998-1017` — move the readmission rule into a shared function; the snapshot calls it with the same result
- Modify: `app/models/factory_schemas.py:458` (`TeamCampaignSummary`)
- Test: `tests/agent_teams/test_campaign_partition.py`; extend `test_agent_team_campaign.py`

**Interfaces**

```python
Group = Literal["done", "under_way", "attention", "held_or_queued", "not_started"]

@dataclass(frozen=True)
class CampaignPartition:
    groups: Mapping[IssueKey, Group]          # each issue once
    closed_without_delivery: frozenset[IssueKey]
    uncertain: frozenset[IssueKey]            # beside the total, never in it
    @property
    def total(self) -> int: ...               # len(groups)

def partition(issues, rows, delivered, *, unplaced_delivery: bool) -> CampaignPartition
def current_departures(departures, items) -> frozenset[IssueKey]
```

- It uses `classify_progress` (`campaign_progress_service.py:28`) for done, remaining, closed and uncertain. Do not write a second rule.
- `rows` are only rows with `milestone_replaced_at IS NULL`. Today the last row of an issue wins, whatever it is (`agent_team_campaign_service.py:281-289`).
- Order for a remaining issue: a `split` or `waiting` mark → `held_or_queued`; `escalated` or `failed` → `attention`; `dispatched`, `verifying`, `ready_for_review`, `awaiting_human_review` → `under_way`; `pending` → `held_or_queued`; no current row, or a `cancelled` one → `not_started`.
- **Returned issues:** a departure is ignored when the issue is in the reading again and has a newer work item, or when the reading is newer than the departure and still selects the issue. Today `departures()` removes the issue for good (`:112-114`, `:268-272`). A `superseded` departure is never ignored.
- An unknown `dispatch_status` goes to `attention`, so that the sum stays complete.

**Response fields** (new, optional): `backlog_note` (`reading`, `no_scope`, `partial`, `not_found`, `too_large`, `failed`); `backlog_repositories: [{scope_id, repository, state: read|unread|not_found|too_large, missing, observed_at}]`; `total_count` (known repositories only); `held_or_queued_count`; `uncertain_closed_count`.

**Old fields**
- `backlog_state` is `available` only when every selected repository has a stored reading. Then `in_scope_count` = `total_count`, also when `uncertain` is not empty, and `not_started_count` is a number.
- With one repository unread: `backlog unavailable`, `in_scope_count` and `not_started_count` are `null`. The other old counts cover what is known.
- `queued_count` = the `held_or_queued` group. Today marked items are in no old count, so the bar is short by them. `dispositions` stays as it is.
- `backlog_observed_at` is the oldest reading.
- `no_scope`: no campaign record, no milestone and no usable parent issue. `reading`: something to select, and no attempt has finished.

**Tests to write first**
- `test_groups_sum_to_the_total`: over every dispatch status, with and without a mark.
- `test_issue_that_left_and_came_back_is_counted_once`, `test_superseded_issue_stays_out`.
- `test_issue_with_only_a_replaced_row_is_not_started`: a `cancelled` row with `milestone_replaced_at`, as D8 leaves it.
- `test_one_unread_repository_is_named_and_the_known_count_stays`; also asserts the old fields.
- `test_unmatched_delivery_gives_a_number_beside_the_total`.
- `test_old_reading_keeps_the_count_and_live_merges_move_it`: a day-old reading and a new delivery.
- `test_note_reading_then_no_scope`.
- `test_partition_equals_the_snapshot_for_the_same_facts`: one fixture, both paths, done, in scope and closed equal.

**Removal probes:** the unread-repository rule for `backlog_state`; the "current rows only" filter.

**Must not change:** the numbers of a snapshot. `test_campaign_snapshot.py` passes unmodified.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(campaign): count every issue once, in one place`

## C4: The Work page uses the same count

**Depends on:** C3.

**Files**
- Modify: `app/services/factory_projection_service.py` — `_campaign_work_scope` (`:816-869`), `_not_started_issues` (`:872`), the row selection in `work_list` (`:767-772`)
- Modify: `app/models/factory_schemas.py:295` (`WorkCampaign`)
- Test: extend `tests/factory/test_factory_api.py`; create `tests/factory/test_work_campaign_count.py`

**Behaviour**
- Remove the live fallback `campaigns.members(...)` (`:838`) and with it the 8-second wait and the 500 `projection_failed`. The route makes no GitHub request.
- Without a reading: `200`, the rows of the campaign's team that the filter selects, `campaign.in_scope = null` and `campaign.note = "reading"`. With one repository unread: the known part and the note.
- Select by issue **and** current row. Today an issue with an old, replaced row appears twice, so `total` can exceed the count. History stays visible in the "All time" scope and on the item page.
- `WorkCampaign` gains optional `counts` (the five groups and `total`), `note`, `repositories`, `uncertain_closed_count`, `observed_at`. `in_scope` and `done` come from C3's partition.
- An open issue whose only row is `cancelled` appears under `not_started`.
- `not_started` is complete for the known repositories. Its length equals the `not_started` group.
- **A finished campaign is no longer read.** It uses its own last stored reading (`campaign_key`). One that finished before the upgrade has none. It then shows the team's items with a delivery or a departure in its period, with `in_scope = null` and `note = "not_recorded"`. See decision 21.

**Tests to write first**
- `test_work_page_answers_when_github_is_down`: a client that raises on every call and is never called.
- `test_work_overview_and_team_row_show_the_same_total`: one database, three routes.
- `test_replaced_rows_are_not_counted_twice`.
- `test_not_started_list_matches_its_group`.
- `test_finished_campaign_keeps_its_own_reading` after the next campaign has started; `test_campaign_finished_before_the_upgrade_says_not_recorded`.
- The existing Supervisor read tests stay green.

**Must not change:** the order, the cursor and the `counts` object of the Work list; `403`/`404`/`422` answers.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(work): show the campaign count without asking GitHub`

## C5: Show the count and its notes on the web

**Depends on:** C4.

**Files**
- Modify: `frontend/src/types/agentTeams.ts:160-190`, `frontend/src/types/factory.ts`
- Modify: `frontend/src/features/factory/components/overview/campaign.ts`, `CampaignBar.tsx:9-16`, `CampaignProgress.tsx:50-90`, `TeamRows.tsx:14-33`
- Modify: `frontend/src/features/factory/components/WorkResults.tsx:37-43,128-132`
- Test: `frontend/tests/overview.test.tsx`, `frontend/tests/work-list.test.tsx`; `frontend/e2e/lane-a/overview-states.spec.ts`

**Texts**, from one function `campaignCount(c)` that the card, the row and the Work page use:

| Facts | Text |
|---|---|
| all read | "12 of 40 done" |
| older than three intervals | "12 of 40 done, as of 10:42" (with the date when it is not today) |
| one repository unread | "12 of 40 done, without owner/name" |
| unmatched deliveries | "12 of 40 done · 3 closed issues could not be matched" |
| never read | "Reading the backlog" |
| nothing to select | "No campaign scope set" |
| not found | "12 of 40 done, as of … · milestone 'v4.7' no longer exists" |
| finished before the upgrade (Work page) | "The backlog of this campaign was not recorded" |
| too large | "This campaign has more than 1,000 issues. The count is not complete" |

- The total is `total_count` when present. An older controller sends no new field: keep today's texts then, including "backlog unknown".
- The bar keeps its hatched end when `backlog_state` is not `available`.
- "backlog unknown" never appears when `backlog_note` is present.

**Tests to write first:** one per table row; `test_old_controller_keeps_its_texts`; `test_card_row_and_work_page_agree` from one fixture; the bar's parts sum to the total; 390 px without horizontal scroll.

**Must not change:** `campaignShown`, `finishedCampaigns`, the campaign page.

- [ ] Write the tests, see them fail, implement, run `npm test`, `npm run lint`, `npm run build` and the e2e spec
- [ ] Commit `feat(web): show the exact campaign count`

---

# Dependencies (#2142, first part)

## D1: GraphQL has its own rate limit

**Depends on:** nothing.

**Facts:** `_is_rest_request` (`github_rate_limit_service.py:55`) leaves `/graphql` out, so no GraphQL limit is observed or respected. The key is the credential only (`:107`). Two methods use GraphQL: `get_commit_status_requirements` (`github_client.py:1181`) and `mark_pull_ready_for_review` (`:1243`). GitHub can report an exhausted GraphQL limit with **HTTP 200** and `errors[].type == "RATE_LIMITED"`.

**Files**
- Modify: `app/services/github_rate_limit_service.py`, `app/services/github_client.py:1181-1268`
- Test: extend `tests/agent_teams/test_github_rate_limit_history.py`, `test_github_client.py`, `test_github_check_history.py`

**Interfaces**
- Observations are keyed by `(credential digest, resource)` with `resource` `core` or `graphql`. `require_available(authorization, request=None, *, resource="core")`. A GraphQL limit never stops REST, and the reverse. A **secondary** limit on either one stops both, as GitHub asks.
- `_before_request` and `_after_response` handle `POST https://api.github.com/graphql`.
- `async def _graphql(self, query: str, variables: dict, *, token=None) -> dict` in the client: one place that sends, checks the endpoint, reads `errors`, records `RATE_LIMITED` with the reset header (or 60 seconds without one) and raises `GithubRateLimited`. Other `errors` raise `GithubGraphqlError(GithubClientResponseError)`. Both existing methods use it and keep their results: `get_commit_status_requirements` still skips a batch with errors other than the limit; `mark_pull_ready_for_review` still raises `httpx.HTTPStatusError` for its callers.
- `polling_status()` and `work_item_note()` (`:199`, `:217`) keep describing REST only.

**Tests to write first**
- `test_graphql_200_with_rate_limited_error_sets_the_cooldown`, `test_no_graphql_request_during_the_cooldown`.
- `test_graphql_limit_does_not_stop_rest`, `test_rest_limit_does_not_stop_graphql`, `test_secondary_limit_stops_both`.
- `test_status_observation_keeps_its_rest_rows_when_graphql_is_limited`: `github_check_history_service.py:140-163` catches it.
- `test_ready_mark_keeps_its_error_type`. Only tests call `mark_pull_ready_for_review` today, so no controller path changes.

**Removal probes:** the HTTP 200 body check; the resource part of the key.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(github): respect the GraphQL limit`

## D2: Read and store "blocked by" links

**Depends on:** D1.

**Files**
- Modify: `app/services/github_client.py`; `app/models/database.py`
- Create: `app/services/issue_links_service.py`
- Test: `tests/agent_teams/test_issue_links.py`

**The query:** one GraphQL request per 100 issues, by alias:

```graphql
query($o: String!, $n: String!) { repository(owner: $o, name: $n) {
  i123: issue(number: 123) { number
    issueDependenciesSummary { totalBlockedBy }
    blockedBy(first: 50) { totalCount pageInfo { hasNextPage }
      nodes { number title state stateReason repository { nameWithOwner } } } } } }
```

The aliases come from validated integers. The measured cost was 1 point for 100 issues with 50 links each; the spec says 3. Both are small.

**Interfaces**

```python
@dataclass(frozen=True)
class Blocker:
    repository: str; number: int; title: str
    state: Literal["open", "closed"]; state_reason: str | None   # COMPLETED, NOT_PLANNED, DUPLICATE, REOPENED
    # GraphQL sends "OPEN" and "COMPLETED", REST sends "open" and "completed". The constructor helper
    # blocker_from(repository, issue) accepts both and stores the form above.

@dataclass(frozen=True)
class IssueLinks:
    issue: IssueKey
    status: Literal["read", "unread"]
    total: int | None
    blockers: tuple[Blocker, ...]
    read_at: datetime | None
    @property
    def unknown_blockers(self) -> int: ...     # total - len(blockers), never below 0

# github_client.py: one batch of at most 100; the raw answer, or an exception from D1's _graphql
async def read_blocked_by(self, owner: str, repo: str, numbers: Sequence[int]) -> dict[int, dict | None]
# issue_links_service.py
async def read_links(client, owner, repo, totals: Mapping[int, int | None]) -> dict[int, IssueLinks]
async def store_links(db, repository, links, *, started_at) -> None
async def load_links(db, repository, numbers) -> dict[int, IssueLinks]
```

- `total_blocked_by(issue: dict) -> int | None` reads `issue["issue_dependencies_summary"]["total_blocked_by"]`. Missing, not an int, a bool or negative → `None`.
- Total `0` → `read`, no request. Total `None` → **query it**; it is "not read" only if the query fails too. Total above 0 → query.
- An answer with any `errors` makes **every** issue of that batch `unread`. The next batch still runs. A `null` issue is `unread`.
- `hasNextPage`, a `null` node, or fewer nodes than the larger of the two totals → the missing ones are unknown blockers.
- `GithubRateLimited` → the rest is `unread`; it does not leave `read_links`.
- One retry of a failed batch, in halves, so that one bad issue does not hold 99 others for long.

**Schema** `github_issue_links`: `repository`, `issue_number` (unique together), `status`, `total`, `blockers` JSON, `read_at`, `attempted_at`. Written only when `started_at` is newer. A failed reading changes `status` and `attempted_at` and keeps the old blockers for display. **No decision reads this table to release an item.** It serves pages, cycles and the chain.

**Tests to write first**
- `test_missing_count_is_not_read_as_none`, `test_zero_makes_no_request`.
- `test_any_error_makes_the_batch_unread`, `test_bad_issue_is_isolated_by_halving`.
- `test_fewer_links_than_the_count_is_an_unknown_blocker`, `test_more_than_50_links_is_unknown`, `test_inaccessible_blocker_is_unknown`.
- `test_closed_blocker_is_kept_with_its_reason`, `test_rest_and_graphql_give_the_same_blocker`.
- `test_101_issues_use_two_requests`, `test_older_reading_does_not_replace_a_newer_one`.

**Removal probes:** the `errors` check; the total comparison.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): read blocked-by links`

## D3: Read the complete ready list

**Depends on:** nothing.

**Facts:** `list_issues_with_label` (`github_client.py:208`) reads one page of 100. `_pending_issues_by_number` (`github_dispatch_scheduler.py:429`) then reads each waiting item with its own request. `_reconcile_closed_issues` (`github_watcher_service.py:710`) reads missing ones again.

**Files**
- Modify: `app/services/github_client.py:208`; `app/services/github_watcher_service.py:450-528` and `_wait_issue_observations` (`:212`); `app/services/github_dispatch_scheduler.py:171-195,429-451`; `app/services/operations_health_service.py:46-59`
- Test: extend `test_github_client.py`, `test_github_watcher_service.py`, `test_github_dispatch_scheduler.py`

**Interfaces**
- `list_issues_with_label` keeps its name and signature. It uses `_campaign_list` with `{"labels", "state": "open", "per_page": "100"}`.
- **Traps:** `_campaign_list` returns an issue twice when it moves between pages; `list_label_issues` (`:446`) raises then, and compares names exactly. Do not copy those two checks. Keep the entry with the newer `updated_at`, and compare repository names without regard to case. `_campaign_list` refuses redirects: a renamed repository must give a named finding, not a silent stop.
- More than 1,000 ready issues: the poll fails as a whole, starts nothing, and opens the finding `ready_list_incomplete` with the number. A part of the list is never used as the whole.
- `poll_scope` returns `ReadyList`: `@dataclass(frozen=True) class ReadyList: issues: dict[int, dict]; read_started_at: datetime`. `run_repo_once` passes its issues to `dispatch_pending` as `issue_labels_by_number` and `issue_details_by_number`. `_pending_issues_by_number` goes. When `poll_scope` writes nothing (`:476-489`), it returns `None`, and that scope dispatches nothing in this round; monitoring goes on.
- **Absent does not mean "label removed".** An item can be missing because a page moved. `poll_scope` confirms every current `pending` row that is absent from the list, **not only those that may be dispatched**, with one call of `get_issues_by_number` before the writer lock, together with the absent milestone waits (`_wait_issue_observations`). `ReadyList.issues` contains the listed and the confirmed issues; admission uses only the listed ones. `_reconcile_closed_issues` takes them from there and does not read them again. An issue that cannot be read is in neither; its item is skipped for this poll with `pending_reason = "issue_unreadable"`. This is the only per-item read that stays in the poll, and it is normally zero.

**Tests to write first**
- `test_ready_issue_101_is_admitted_and_dispatched`.
- `test_no_request_per_waiting_item`: 40 pending items, the request count does not grow with them.
- `test_issue_that_moves_between_pages_is_kept_once`, `test_issue_missing_from_the_list_is_confirmed_before_any_change`, `test_marked_and_paused_items_are_confirmed_too`, `test_confirmed_issue_without_a_label_is_not_admitted`.
- `test_page_two_failure_starts_nothing`, `test_poll_that_writes_nothing_dispatches_nothing`.
- `test_repository_name_in_another_case_still_polls`, `test_renamed_repository_opens_a_finding`.
- `test_milestone_waits_use_the_complete_list`.

**Removal probes:** the confirmation read; the refusal of an incomplete list.

**Must not change:** admission rules, `_upsert_item`, the milestone routes, the order commit → `record_admissions` (`:528-530`).

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dispatch): read the complete ready list`

## D4: Keep the merge commit with each delivery

**Depends on:** nothing.

**Facts:** `record_merged_delivery` (`factory_audit_service.py:730`) stores repository, issue and pull request in the snapshot, so the record survives the team. It does not store the merge commit. `SAFE_SNAPSHOT_FIELDS` (`:82`) would drop it; the after-values list (`:64`) already allows it. The automatic merge passes only the number (`github_verification_service.py:3638-3642`) and throws away the answer of `merge_pull`, which has `sha`.

**Files**
- Modify: `app/services/factory_audit_service.py:82,730-783,821-870`; `app/services/github_verification_service.py:3604-3642`; `app/services/campaign_progress_service.py`. No change, but covered by the tests: `github_accepted_delivery_service.py:192`, `github_terminal_revision_service.py:665`, `github_watcher_service.py:960`
- Test: extend `tests/factory/test_pull_request_facts.py`, `tests/agent_teams/test_github_verification_service.py`, `test_merged_item_settlement.py`, `test_recovery_merge.py`

**Behaviour**
- Snapshot field `merge_commit_sha`, 40 lower-case hex characters. Anything else is left out.
- **An open pull request also has a `merge_commit_sha`: a test merge.** Take it from a pull request only when `merged is True` and `merged_at` is set.
- Automatic merge: take `sha` from the `merge_pull` answer when `merged is True`. An answer without it is still a merge; the commit is then unknown and is filled in later.
- `record_pull_request_facts` adds `merge_commit_sha` to its values. This fills records from the automatic merge within some polls.
- `merge_commit_sha` is **not** added to `_STABLE_EVIDENCE_FIELDS` (`:387`): a repeated delivery record with a commit must match the first one without it.
- `async def delivery_records(db, issues: Collection[IssueKey]) -> dict[IssueKey, list[DeliveryRecord]]` in `campaign_progress_service.py`, across all teams, from audit events only (`event_kind = "delivery_evidence"`, `delivery_outcome = "delivered"`, `fact_source = "github_pull_request_merged"`, so an accepted design without a merge is not in it; plus the `superseded` end events of decision 3), joined with the pull facts by the lower-case artifact. `DeliveryRecord(event_id, repository, issue_number, pr_number, merge_commit_sha, delivered_at, superseded: bool)`. **No join to work items or scopes**: they can be deleted. Select explicit columns, because U1 runs this on an older schema.
- `async def read_merge_commit(client, record, *, token) -> str | None` reads the pull request of an older record and checks that it is merged and belongs to that repository. It writes nothing, because U1 uses it. `async def fill_merge_commit(db, client, record, *, token) -> str | None` calls it and stores the result once as a pull-facts event. For a record without a living scope it stores the event without a scope key.

**Tests to write first**
- `test_each_merge_path_records_its_commit` (parametrized over the call sites of `_mark_merged_with_fact`: `:1181`, `:1230`, `:1659`, `:2510`, `:2672`, `:3080`, `:3307`, `:3640`, and the three in other files named above).
- `test_test_merge_commit_of_an_open_pull_is_not_recorded`.
- `test_replayed_delivery_with_a_commit_matches_the_first_record`.
- `test_record_survives_the_deletion_of_its_team`, `test_old_record_is_filled_from_the_pull_request_once`.
- `test_squash_and_rebase_record_the_commit_on_the_branch`.

**Removal probes:** the `merged is True` check; the repository check in `read_merge_commit`.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/agent_teams -q`
- [ ] Commit `feat(audit): keep the merge commit of a delivery`

## D5: The done rules

**Depends on:** D2, D4.

**Files**
- Create: `app/services/dependency_rules.py` (pure), `app/services/dependency_facts.py` (loads)
- Modify: `app/services/github_client.py:723` — `is_commit_ancestor` accepts `token: str | None`, as `_headers` does already
- Test: `tests/agent_teams/test_dependency_rules.py`, `test_dependency_facts.py`

**Interfaces**

```python
@dataclass(frozen=True)
class BaseTarget:
    repository: str; branch: str; head_sha: str | None      # None: the head could not be read

@dataclass(frozen=True)
class BlockerFacts:
    unfinished: frozenset[IssueKey]                         # rule 2
    deliveries: Mapping[IssueKey, DeliveryRecord]           # rule 3, the newest one
    contained: Mapping[tuple[str, str, str], bool]          # (repository, merge sha, head sha)

@dataclass(frozen=True)
class BlockerResult:
    blocker: Blocker; done: bool; reason: HoldReason | None
    rule: Literal["2", "2a", "3", "4", "5"]
    merge_commit_sha: str | None                            # set when check 3 must prove it

@dataclass(frozen=True)
class Hold:
    reason: HoldReason                                      # the first one by the order above
    blockers: tuple[BlockerResult, ...]                     # the undone ones

def resolve_blocker(blocker, target: BaseTarget, facts: BlockerFacts) -> BlockerResult
def resolve_links(links: IssueLinks, target, facts) -> Hold | None
async def load_facts(db, blockers, targets) -> BlockerFacts
async def prove_merges(db, client, scope, blockers, targets, facts, *, store: bool = True) -> BlockerFacts
```

**The rules, in this order**

| Rule | Condition | Result |
|---|---|---|
| 2 | a work item of any team in this factory for that repository and number, `milestone_replaced_at IS NULL`, status not in `FINISHED_STATUSES` | not done, `blocked` |
| 2a | open, with GitHub's state reason `REOPENED`, and a delivery record exists | not done, `blocker_reopened`. Without a delivery record it is ordinary open work: rule 5, `blocked` |
| 3 | a delivery record with a pull request; a `superseded` end event counts here only when the issue is closed as `COMPLETED` | same repository: done when the merge commit is in `target.head_sha`; not in it → `merge_not_in_base`; no commit, no head or no answer → `merge_unproven`. Other repository: done |
| 4 | closed, reason `COMPLETED` | done |
| 5 | closed `NOT_PLANNED` or `DUPLICATE` | not done, `blocker_cancelled` |
| 5 | anything else, also closed without a reason | not done, `blocked` |

- The state comes from the link reading of this poll. The factory's own rows decide first, so a blocker that the factory closed after a merge into another branch is not done.
- `unknown_blockers > 0` → `blocker_unknown`. `status == "unread"` → `links_unread`.
- `prove_merges` runs outside a transaction. It asks only for blockers that reach rule 3 in the same repository. For a delivery without a merge commit it first calls D4's `fill_merge_commit`, or `read_merge_commit` when `store` is false (U1). The token comes from `github_approval_service.github_read_token(scope)` (`:442`); `None` means the client's own token. It reads the head of the waiting scope's branch once per scope and poll: `normalize_base_ref` (`github_verification_service.py:785`), then `get_ref` (`github_client.py:643`), then `is_commit_ancestor` (`:723`).
- **A proof is remembered only for the exact pair of commits**, never for a branch name. A positive or negative answer for two commits is permanent. A new head needs a new answer. Proofs are kept in memory in `dependency_facts.py`: at most 10,000, keyed `(repository, merge sha, head sha)`, the oldest dropped first. `prove_merges` fills them and `load_facts` puts them into `contained`, so the check under the lock (D10) sees them. After a restart the polls prove them again. At most 50 comparisons per scope and poll; the rest is `merge_unproven` until a later poll.
- Loaders select explicit columns and no entity with the new columns, so that U1 can use them on the old schema.

**Tests to write first**
- One test per table row, named `test_rule_2_…` to `test_rule_5_…`.
- `test_rule_order` (parametrized): closed as completed with a stopped item → rule 2; delivered to another branch and closed as completed → rule 3; delivered in another repository and still open → rule 3.
- `test_rule_2a_reopened_with_its_merge_in_the_branch_holds`, `test_issue_left_open_after_its_merge_is_done`, `test_reopened_then_closed_as_completed_is_done_again`.
- `test_superseded_original_that_is_open_is_not_done`, `test_superseded_and_closed_needs_its_merge_in_the_branch`.
- `test_proof_is_seen_by_a_later_load`, `test_store_false_writes_nothing`.
- `test_merge_reaches_the_branch_later`: false at the old head, true at the new one.
- `test_branch_moved_back_is_asked_again`: a proof for the old head is not used.
- `test_blocker_on_another_team`, `test_delivery_of_a_deleted_team`, `test_deferred_item_is_not_done`, `test_replaced_item_is_not_unfinished`, `test_reopened_issue_without_a_delivery_is_not_done`, `test_retried_item_is_not_done`.
- `test_unreadable_pull_request_is_unproven_not_done`.

**Removal probes:** rule 2 before rule 4; rule 2a before rule 3; rule 3 before rule 4; the condition for `superseded`; the head SHA in the proof key.

**Must not change:** nothing calls this yet.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): decide when a blocker is done`

## D6: Read the links of the whole campaign

**Depends on:** C2, D2.

The poll reads the links of ready issues. The chain, the cycles and the reasons of unlabelled issues also need the links of the other campaign issues, open and closed.

**Files:** `app/services/campaign_reading_job.py`; `tests/agent_teams/test_campaign_reading_job.py`

- After a `complete` reading is stored, call `read_links` for the issues whose stored total is not 0, and store the result. Total 0 is stored without a request.
- A failed link reading never makes the campaign reading fail, and it does not change the count.
- Read again when `total_blocked_by` or the state of the issue changed, or when the last reading is older than ten minutes. A change of a blocker's state does not change the waiting issue, hence the ten minutes.
- When the GraphQL quota is below 500, this job waits. The poll does not.

**Tests to write first:** `test_unlabelled_and_closed_issues_get_links`, `test_link_failure_keeps_the_count`, `test_unchanged_issues_are_not_read_each_minute`, `test_low_graphql_quota_is_left_to_the_poll`, `test_poll_and_job_keep_the_newer_reading`.

**Removal probe:** the quota reserve.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): read the links of the campaign`

## D7: The "started" moment and the release of unstarted attempts

**Depends on:** nothing. First of the `github_dispatch_service.py` chain.

**Facts:** `dispatched` is set before the brief (`_claim_dispatch_start`, `:1270`). `reset_for_retry` (`:869`) does not clear `brief_message_id`, but a failed Mail leaves it empty although the launch carries the brief (`slot_prompt_overrides`, `:1675`). A pending item with a `dispatch_nonce` occupies its builder (`occupied_work_condition`, `:120`).

**Files**
- Modify: `app/models/database.py` (`GithubWorkItem`): `first_brief_at: datetime | None`; `app/database.py`
- Modify: `app/services/github_dispatch_service.py:1640-1755,2287-2330`
- Test: `tests/agent_teams/test_dispatch_started.py`

**Behaviour**
- Set `first_brief_at`, when it is empty, **before** the call of `send_direct_message` in `_send_dispatch_brief_to_slot`. That call commits the session, so the Mail and the moment are stored together. The `except` branch (`:2326`) calls `recover_session(..., discard=True)`: without it, only SQL errors roll back (`session_recovery.py:25`), and the next commit would store the moment of a failed send. If the send failed after its commit, the moment stays.
- Also set it when the launch did not fail, and when its outcome is unknown (`launch_outcome_unknown`, `:1690`): the agent may have the brief.
- It is never cleared: not by a retry, a handoff or a resume. A new work item after a milestone return starts empty.
- Backfill once: every row that is not `pending`, because a stopped row whose Mail failed may still have had its brief. Backfill at each start: rows with `brief_message_id`, `ack_received_at` or `pr_number`, which covers a downgrade and a second upgrade. The first rule must not run again: v4.7 knows which of its own stopped rows never got a brief. Value: `dispatched_at`, else `created_at`.
- `async def release_unstarted_attempt(self, db, scope, item, *, identity, acquisition=None, pending_reason, status_note) -> bool`: one conditional update on the item identity **and** `first_brief_at IS NULL`. It sets `pending`, clears `_ATTEMPT_MARKERS` (`:87`), `owner_slot_id`, `routing_method`, `dispatched_at`, `workspace_wait_reason` and sets `approval_round_count = 0`. After the commit it calls `force_release_acquisition` with the exact lease. When the item changed, it returns `False` and releases nothing. When the credential of the workspace cannot be revoked, the item is free and the note says that the workspace is not.

**Tests to write first**
- `test_started_is_stored_with_the_brief`: the session is discarded after the send, and a new one sees both.
- `test_failed_mail_with_a_good_launch_is_started`, `test_unknown_launch_is_started`.
- `test_failed_mail_and_failed_launch_is_not_started`: once with a database error, once with an ordinary exception.
- `test_retry_keeps_started`, `test_new_item_after_a_milestone_return_is_not_started`, `test_backfill`, `test_second_start_keeps_an_unstarted_stopped_row`.
- `test_release_frees_the_builder_and_the_workspace`: `slot_is_busy` is false and another item can take both.
- `test_release_refuses_a_started_item`, `test_release_refuses_a_changed_lease`.

**Removal probes:** `first_brief_at IS NULL` in the release; clearing the nonce.

**Must not change:** the existing refusal paths (`_release_auth_refusal`, `:837`).

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dispatch): remember when work really started`

## D8: Removing the ready label withdraws quietly

**Depends on:** D3, D7.

**Facts:** a missing label on a pending item escalates it as `dispatch_label_removed` (`dispatch_pending`, `:1447-1471`). A `cancelled` row stops a new admission unless a milestone deferral exists (`_upsert_item`, `github_watcher_service.py:595-602`). `_scope_identity_in_use` (`app/api/v1/agent_teams.py:823`) refuses a repository change while a row is `pending`.

**Files**
- Create: `app/services/github_withdrawal_service.py`
- Modify: `app/services/github_watcher_service.py` (after the admission commit, `:528`); `app/services/github_dispatch_service.py:1447-1471`
- Test: `tests/agent_teams/test_quiet_withdrawal.py`; adapt the cases in `test_github_dispatch_service.py`

**Behaviour**
- `async def withdraw_unstarted(db, scope, item, *, issue, reason: Literal["label_removed", "issue_closed"]) -> bool`. Only for `pending` items with `first_brief_at IS NULL`, and only from a confirmed reading of the issue (D3).
- **`poll_scope` calls it after the admission commit,** for every such row whose confirmed issue has no label or is closed, **whatever its hold, mark or pause state**. `dispatch_pending` is the wrong place: it returns early for a paused team (`:1370-1376`) and never sees a marked or held item (`:1391-1397`). Its branch at `:1447` stays for started items only.
- In one transaction: `dispatch_status = "cancelled"`, `pending_reason = NULL`, `milestone_replaced_at = now`, and an audit event `work_item_withdrawn` with the reason, the issue and the actor `github_dispatch_scheduler`. A prepared attempt is released first with D7's function.
- **Why `milestone_replaced_at`:** the unique index, admission, marks and counts all read "current row" as `milestone_replaced_at IS NULL`. The row becomes history, and the next poll with the label creates a new item. No new status is needed.
- Use a new event kind. `stopped_work_item_ended` would count as a departure from the campaign (`campaign_record_service.departures`, `:389`).
- No Mail, no attention entry, no operations finding.
- An open issue that has another milestone is not withdrawn here. `_reconcile_closed_issues` (`github_watcher_service.py:750`) defers it in the same poll, as today.
- A **started** item that is pending again after a retry keeps today's escalation.

**Tests to write first**
- `test_label_removed_withdraws_without_an_alarm`: no Mail, no escalation, not in attention.
- `test_label_added_again_starts_a_new_item`.
- `test_marked_item_is_withdrawn_when_its_label_is_removed`, `test_withdrawal_runs_while_dispatch_is_paused`, `test_issue_that_also_left_the_milestone_is_deferred`.
- `test_repository_and_branch_can_change_after_withdrawal`: `PATCH` of the scope answers 200.
- `test_started_item_still_escalates`, `test_prepared_unstarted_item_frees_its_workspace`.
- `test_unconfirmed_absence_withdraws_nothing`, `test_closed_issue_does_not_start`.
- `test_withdrawal_and_claim_race`: the claim wins or the withdrawal wins, never both.
- `test_retrospective_ignores_withdrawn_rows`.

**Removal probes:** the started check; the confirmation.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(dispatch): withdraw work quietly when its label is removed`

## D9: Hold waiting items in the poll

**Depends on:** D5, D8.

**Files**
- Modify: `app/models/database.py`, `app/database.py`: `dependency_hold` JSON (`none_as_null=True`)
- Create: `app/services/dependency_hold_service.py`
- Modify: `app/services/github_watcher_service.py` (after the admission commit, `:528`); `app/services/github_work_item_disposition_service.py:77`; `app/services/github_dispatch_service.py:1391-1397`; `app/services/factory_projection_service.py:518-535`; `app/services/agent_team_campaign_service.py:276-280`
- Test: `tests/agent_teams/test_dependency_hold.py`

**The stored decision** `dependency_hold`: `{"reason", "blockers": [{"repository", "number", "title", "reason"}], "source": "poll" | "start" | "workspace", "read_at"}`. `null` means "no hold known". D11 adds `head_sha` and `until` for a workspace hold, D12 adds `marked`.

**Order in a poll**
1. The ready list (D3), then `read_links` for its open issues, before the writer lock (`:476`), like the design references. `store_links` keeps the result for the pages.
2. Admission and its commit, unchanged. Then the withdrawals (D8).
3. `evaluate_scope(db, scope, client, ready)`, for every current item that is not finished: load facts, prove merges outside a transaction, load the facts **again**, resolve, and store with a conditional update (`id`, and `dispatch_status` and `first_brief_at` as they were loaded).
4. A newly held item that has a prepared attempt is released with D7's function. From this item on, `release_unstarted_attempt` has the parameter `dependency_hold: dict | None = None`, which it stores in the same update.
5. **The reason is visible from this item on:** the text of the hold also goes into `status_note`, only for an item that is really held. For a blocker in another repository it is "Waiting for an issue in another repository", because every reader gets this field. When the hold ends, the note is cleared if it still has that text.

**Selection:** `pending_dispatch_allowed()` gets `dependency_hold IS NULL OR first_brief_at IS NOT NULL`. It is the one condition for `dispatch_pending`, the claim (`:1233`), the owner's queue position and the dispatch order. The last two lists use `~disposition_condition("waiting")` or the display today; add the hold there. A held item has no position.

- A started item keeps its hold as information (`warning`), and no link blocks it.
- An exception in the evaluation: items whose links total 0 go on; the others get `links_unread`. It does not stop the poll. `GithubRateLimited` on REST still ends the poll as today.
- A paused team is evaluated too: the poll runs then.
- Recovery-only mode does not dispatch, so it is not evaluated.
- While D12 is not merged, the old "waiting" mark rule stays beside the hold. Both must allow the item.

**A test seam:** existing tests call `poll_scope` and `dispatch_pending` with small fakes (about 170 calls, also in `tests/factory` and in root test files). Add a fixture in `tests/conftest.py` that gives a fake a `read_blocked_by` answer with no links. **Production code gets no "missing method means no links" branch.**

**Tests to write first**
- `test_open_blocker_holds`, `test_link_removed_releases_in_the_next_poll`, `test_link_added_holds_in_the_next_poll`.
- `test_links_failure_starts_items_without_links`: GraphQL down, one item with and one without links.
- `test_held_item_does_not_take_the_builder_or_a_place`: the held item is first in the order, the free one starts and is position 1.
- `test_merge_during_the_evaluation_uses_the_second_read`.
- `test_every_team_is_held`: two teams on one repository.
- `test_held_prepared_item_is_released`, `test_started_item_is_not_held`, `test_first_poll_after_the_upgrade_holds_before_it_dispatches`.
- `test_hold_is_not_written_over_a_claimed_item`, `test_started_item_keeps_the_link_as_information`.
- `test_held_item_is_withdrawn_when_its_label_is_removed`: also while the team is paused.
- `test_reason_is_in_the_status_note_and_goes_with_the_hold`, `test_status_note_hides_a_blocker_in_another_repository`.

**Removal probes:** the hold in `pending_dispatch_allowed`; the second fact load; the status condition in the update.

**Must not change:** routing, difficulty, priority order, workspace choice.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(dependencies): hold items until their blockers are done`

## D10: Read the issue again before the start

**Depends on:** D9.

**Files**
- Modify: `app/services/github_dispatch_service.py` — `dispatch_pending` just before `_claim_dispatch_start` (`:1536`); `_claim_dispatch_start` (`:1211`); `resume_prepared_attempt` (`:1965`) needs no change, its item goes through the same path
- Modify: `app/services/dependency_hold_service.py`
- Test: `tests/agent_teams/test_dependency_start_check.py`

**Behaviour**
- `async def check_before_start(db, client, scope, item) -> StartCheck` with `StartCheck(outcome: "start" | "held" | "withdraw" | "milestone_left" | "unreadable", hold, facts, details)`.
- It reads the issue with `get_issue` (`github_client.py:469`): state, labels, milestone, `total_blocked_by`. It reads the links only when the total is not 0. So an item without links needs no GraphQL.
- **Ask only when the item can start now.** The claim refuses a busy builder and a full repository, so check `slot_is_busy` and `scope_active_count` first without a request. Otherwise every waiting item costs a request in every poll again.
- The new labels also decide the difficulty and the lane again. If the owner chosen before is no longer possible, the item waits for the next poll.
- Then `_claim_dispatch_start(..., links=...)`. Under its lock it loads the facts again and resolves, **for every unstarted item**. It uses only the merge proofs that D5 keeps. A blocker without a proof is `merge_unproven` until the next poll. The existing select with `pending_dispatch_allowed()` (`:1232`) stays, so that a mark is still checked under the lock; only its precondition `attention_disposition is not None` goes.
- The claim returns `ClaimResult(claimed: bool, merges: tuple[str, ...])` instead of a bool. `merges` are the merge commits of the same-repository blockers that were done by rule 3; D11 needs them. For a started item it is empty. The caller tests `.claimed`: the object itself is always true.
- Results: `held` → store the hold with `source = "start"`, next item. `withdraw` → D8. `milestone_left` → `defer_milestone_exit`. `unreadable` → `pending_reason = "issue_unreadable"`, next item. A REST limit ends the round.
- A started item is not held by a link. Its label and milestone are still checked as today.
- The brief uses the details of this second reading.
- `client` is `None` in some callers and tests: the function then uses the module's `github_client`, never "no check".

**Tests to write first**
- `test_link_added_after_the_poll_holds`, `test_label_removed_after_the_poll_withdraws`, `test_milestone_changed_after_the_poll_defers`.
- `test_blocker_reopened_as_unfinished_work_between_check_and_claim`: only the check under the lock sees it.
- `test_mark_set_between_check_and_claim_holds`, `test_refused_claim_starts_nothing`, `test_claim_returns_the_merges_of_done_blockers`.
- `test_unreadable_issue_does_not_start_and_does_not_stop_the_next_one`.
- `test_graphql_limited_item_without_links_starts`.
- `test_busy_builder_costs_no_request`, `test_ten_waiting_items_and_one_free_builder_cost_one_read`.
- `test_held_item_leaves_no_workspace_and_no_busy_builder`.

**Removal probes:** the check under the lock; the links read; the label check.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dependencies): read the issue again before the start`

## D11: Check the prepared workspace

**Depends on:** D10.

**Facts:** a workspace that the item already holds is returned without a reset (`github_workspace_service.acquire`, `:205-220`). A new one is fetched and reset to `scope.base_ref`; `origin/HEAD` is resolved afterwards from a local reference (`resolve_attempt_base_ref`, `:585`). So the branch that the poll asked about and the code on disk can differ.

**Files**
- Modify: `app/services/github_workspace_service.py` — beside `resolve_attempt_base_ref`
- Modify: `app/services/github_dispatch_service.py` — between `resolve_attempt_base_ref` (`:1577-1582`) and `prepare_attempt` (`:1608`)
- Modify: `app/services/dependency_hold_service.py` — the poll keeps a workspace hold
- Modify: `app/services/operations_health_service.py` — the finding `dependency_base_mismatch`
- Test: `tests/agent_teams/test_dependency_workspace_check.py` with real temporary git repositories

**Interface:** `async def missing_merges(self, workspace, shas: Collection[str]) -> list[str]`. For each SHA: `git -C <path> merge-base --is-ancestor <sha> HEAD`. Exit 0 = contained. Exit 1, 128 (unknown commit), 124 (timeout) or anything else = missing. The SHA was validated as 40 hex characters.

**Behaviour**
- Check `ClaimResult.merges` (D10). No GitHub request.
- It runs for a kept lease too, and for a prepared attempt that never got a brief.
- Missing → `release_unstarted_attempt` with `dependency_hold = {"reason": "merge_not_in_base", "source": "workspace", "head_sha", "until", …}`. The next lease gets a fresh fetch and reset.
- `evaluate_scope` would replace this hold in the next poll, because GitHub says that the merge is in the branch. So it keeps a hold with source `workspace` until `until` (five poll intervals) has passed or the head that the poll sees differs from `head_sha`. Another reason to hold replaces it at once. Without this wait the item takes and returns a workspace in every poll.
- The number of such holds in a row is counted per item in memory, like the missed admissions (`operations_health_service.py:445`); a passed check resets it. After three, open `dependency_base_mismatch`: the local default branch and GitHub's differ, or a branch was replaced.
- A merge that was squashed or rebased works, because GitHub reports the commit on the branch.

**Tests to write first** (real git)
- `test_merge_squash_and_rebase_are_contained`.
- `test_branch_moved_back_after_the_choice_does_not_start`, `test_replaced_branch_with_the_same_name_does_not_start`, `test_renamed_default_branch_does_not_start`.
- `test_kept_older_workspace_is_released`, then the next poll starts in a fresh one.
- `test_unknown_commit_and_timeout_are_missing`.
- `test_release_gives_back_builder_and_workspace`, `test_no_brief_and_no_launch_on_failure`: the launcher is never called.
- `test_no_github_request`, `test_repeated_failure_waits_and_opens_one_finding`.
- `test_next_poll_keeps_the_workspace_hold`, `test_new_head_ends_the_workspace_hold`.

**Removal probes:** the check itself; the treatment of exit 128 as missing; the rule that keeps the hold.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dependencies): prove the merges in the prepared workspace`

## D12: The existing "waiting" and "split" marks

**Depends on:** D11, D14.

**Files**
- Modify: `app/services/github_dispatch_service.py` (the claim); `app/services/agent_team_summary_service.py`; `app/services/github_work_item_disposition_service.py:77-95,159-223`; `app/api/v1/github_coordination.py:43-63`; `app/api/v1/route_authority.py:411`; `app/models/schemas.py:3492-3540`; `app/services/dependency_hold_service.py`; `app/services/supervisor_caller.py` (`SUPERVISOR_WRITES`)
- Test: extend `tests/agent_teams/test_work_item_dispositions.py`, `tests/users/test_supervisor_writes_and_mail.py`

**Behaviour**
- A new `waiting` mark on a `pending` item: `409 use_blocked_by_link`, message: "This item has not started. Open issue #N on GitHub and add 'blocked by #M'. The factory holds it until #M is delivered." A pending item that has started is refused with `disposition_invalid_work_item_state`.
- Existing pending marks become a virtual same-repository blocker for the resolver. The old rule "any merged or completed row releases it" (`:80-91`) goes: it ignored the branch and other teams' unfinished work. The state of the marked issue comes from a REST read in the poll, at most one per distinct number, through D2's `blocker_from`.
- **A mark holds a pending item whether or not it has started,** until its issue is done by the rules or the mark is cleared. Today it does so too: a retried item can carry one. The stored hold gets `"marked": true` when the mark's blocker is undone. The gate in `pending_dispatch_allowed()` becomes: no hold, or started and the hold is not `marked`. The check under the claim's lock runs for every unstarted **or marked** item.
- If the evaluation or the read of the marked issue fails, the item counts as one with links: it gets `links_unread` with `"marked": true`, also when its links total 0.
- **Clear:** `DELETE /agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition`, body `{"reason"}`, same authority as the `PUT`, audited as `work_item_disposition` with `after_values.kind = null`. For `waiting` on pending and stopped items, and for `split`. No mark: `200` with `cleared: false`.
- `split` never releases anything. `load_display_states` keeps counting merged parts for the Leader's "ready to end".
- A `waiting` mark on a stopped item stays as it is, and the poll resolves its issue in the same way. When it is done, `dependency_problems` (D14) gets the reason `dependency_done`: "#123 is done. This item can be retried." The poll stores this on the item as `dependency_hold = {"reason": "dependency_done", …}`; the next evaluation after a retry replaces it. Without it nobody would think of the item again, because D13 stops telling Leaders to retry.
- The Mail shim has no tool for the `PUT` today, so this item adds none for the `DELETE`. Both accept the Leader's Mail session.

**Tests to write first**
- `test_new_mark_on_unstarted_item_explains_the_link`, `test_stopped_item_can_still_wait`.
- `test_old_mark_follows_the_done_rules`: merged into another branch → still held.
- `test_old_mark_clears_and_the_item_starts`, `test_clear_is_audited`, `test_clear_authority` (Leader, Director, Supervisor on an acting team; refused for a member and another team).
- `test_split_mark_releases_nothing`.
- `test_old_mark_on_a_started_item_still_holds`, `test_marked_item_does_not_start_when_the_evaluation_fails`.
- `test_stopped_waiting_item_returns_when_its_dependency_is_done`.

**Removal probes:** the refusal; the authority entry; `marked` in the gate.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/users -q`
- [ ] Commit `feat(dependencies): marks follow the same rules as links`

## D13: Leaders stop keeping a dependency list

**Depends on:** D12 (and so D14). The factory must hold and release by itself, and name a stopped item that can be retried, first.

**Files and text**

| Where | Now | Then |
|---|---|---|
| `github_dispatch_service.py:2232-2253`, `_leader_unblock_instructions` | "DEPENDENCY UNBLOCKING": build a map from issue text, retry stopped items | "DEPENDENCIES: The factory reads GitHub's 'blocked by' links and starts each item when its blockers are done. Do not keep a list and do not retry an item because a blocker closed, unless its reason says that it can be retried. To change an order, ask for the link to be changed on GitHub. Reasons are in `synth_city_list_work_items` and the backlog coordination read." |
| same function, "PR REVIEW LOOP" and later | review loop, unfinished owner work | **unchanged** |
| `github_dispatch_service.py:4861-4910`, `notify_blocker_merged` | lists stopped items and asks for retries | "Merged: issue #N. The factory starts what was waiting for it and names a stopped item that can be retried." |
| `mcp_shim/agent_mail_server.py:1613-1619`, `synth_city_list_work_items` | "per your dependency map" | "List this team's work items, their state and what they wait for." |
| `mcp_shim/agent_mail_server.py:1686-1692`, `synth_city_retry_work_item` | "whose blockers are now resolved … prerequisite #816 merged" | "Request a new attempt of a stopped item after its cause is fixed. Not for dependencies." |
| `mcp_shim/agent_mail_server.py:1704`, `synth_city_get_backlog_coordination` | "Reconcile reviewed dependency/milestone gates" | milestone gates only |
| `github_coordination_service.py:581` | "reviewed dependency/milestone packet" | "reviewed milestone packet"; say that links are the factory's job |
| `docs/autonomy.md:64-67` | "The Leader still handles dependencies written in prose. Keep dependent issues unready" | label every prepared issue at the start; the link holds it |

- `synth_city_list_work_items` returns `dependency_hold` for each item, so that Leaders see the reasons.
- Keep the Mail kind `github_dispatch_blocker_merged` (`agent_mail_service.py:77`), its subject and its payload keys. `escalated_items` becomes an empty list: released clients and running agents may read it.
- Regenerate, do not edit: `integrations/pi-agent-mail/manifest.ts` (`scripts/generate-pi-mail-manifest.py`) and `app/services/tool_catalog_schemas.json` (`scripts/tool-catalog-schemas.py`).
- `synth_city_report_backlog_assessment` keeps the value `dependency_blocked` for running agents.
- Agents that are running keep their old instructions until they are launched again. The release notes say so.

**Tests to write first**
- `test_no_leader_text_asks_for_a_dependency_list`: scans the bootstrap text, the merge notice and every tool description for "dependency map", "Blocked by #", "prerequisite #", "blockers are ALL".
- `test_review_loop_and_owner_followup_text_is_unchanged`: compares the kept part with its text of today.
- `test_merge_notice_names_no_retry`.
- Update the tests that pin the old text: `test_github_dispatch_service.py`, `test_agent_team_api.py`, `test_github_recovery_gate.py`, `test_v17_legacy_consumer_matrix.py`, `tests/agent_mail/test_dispatch_status_tool.py`. Change only the dependency part.

- [ ] Write the tests, see them fail, implement, run the whole backend suite
- [ ] Commit `feat(dependencies): Leaders no longer keep a dependency list`

## D14: Cycles, attention and health findings

**Depends on:** D6, D9.

**Files**
- Modify: `app/services/dependency_rules.py` (`find_cycles`), `dependency_hold_service.py`, `operations_health_service.py`, `agent_team_summary_service.py` (beside `required_ci_unreadable`, `:748`, and its two filters, `:855-928`), `models/factory_schemas.py`
- Modify: `frontend/src/features/factory/components/OperationsFindings.tsx:23` (the words of the new kinds)
- Test: `tests/agent_teams/test_dependency_attention.py`

**Cycles**
- `def find_cycles(edges: Mapping[IssueKey, Collection[IssueKey]]) -> list[tuple[IssueKey, ...]]`: strongly connected components with more than one issue, or an issue that blocks itself. Iterative, not recursive. Sorted by the lowest issue.
- Edges: the links of this poll for ready issues, and the stored links (D2 table) for the others, open and undone only. A cycle through an unlabelled issue or another repository is found when its links are stored. An edge whose blocker is done is not part of a cycle.
- A stored link can **add** the reason `cycle` to an item that is held anyway. It never releases one.

**Attention:** a new optional summary field, because the Go client validates the codes of `attention` (`clients/synth/internal/factory/team_attention.go:214`):

`dependency_problems: [{scope_id, repository, reason, issue_numbers, work_item_id?, blocker: {repository, number}?, text}]`, at most 64, and `dependency_problems_complete`.

- One entry per cycle, with all its issues. One entry per pair of issue and blocker for the other reasons.
- Reasons from the table above with "attention", for held items and for campaign issues without a work item. A started item only has its warning (D15).
- A campaign issue without the ready label is in the Work table (D15). It is a problem only when labelled work waits for it and nothing else will move it: it is open, has no label, no current work item and no undone blocker. Then one entry `label_missing`: "#123 has no ready label and #124 waits for it", with all the issues that wait for it. An original that was split by hand appears here when its parts are done, which is the moment to close it.
- The entries follow the team and repository filters and a Supervisor's team limits.

**Health:** `dependency_links_unreadable`, one per scope, after 5 polls in a row with an unread item. The detail names up to 10 issues. It closes at the first poll that reads all. During a known GraphQL cooldown the detail says until when.

**Tests to write first**
- `test_cycle_of_two_and_three`, `test_self_link`, `test_two_cycles_are_two_entries`, `test_done_blocker_breaks_the_cycle`, `test_1000_issue_line_does_not_overflow`.
- `test_all_issues_of_a_cycle_are_held_and_named_once`, `test_issue_behind_a_cycle_waits_for_it`: its reason is `blocked`.
- `test_problem_of_an_issue_without_a_work_item`.
- `test_unlabelled_blocker_without_work_is_named_once`, `test_unlabelled_blocker_that_waits_itself_is_quiet`.
- `test_finding_opens_after_five_polls_and_closes`, `test_one_bad_poll_is_quiet`.
- `test_supervisor_and_filters`.

**Removal probe:** "done blockers are left out of the edges".

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): name cycles and problems once`

## D15: Reasons in the Work API

**Depends on:** C4, D14.

**Files**
- Modify: `app/models/factory_schemas.py:210,286`; `app/services/factory_projection_service.py:59-108,452-497,872-937`; `app/services/github_work_item_projection.py` if it builds the legacy row
- Test: extend `tests/factory/test_factory_projection_reasons.py`, `test_factory_api.py`

**Response**
- `WorkProjection.dependencies` and `WorkNotStartedIssue.dependencies`, optional: `{state: "held" | "warning", reason, text, blockers: [{repository, number, title, url, reason, text, hidden}], read_at}`. A done blocker is not listed.
- A held item keeps `category = "queued"` and `dispatch_status = "pending"`. Its `waiting` gets `actor: "unknown"`, `reason_code: "dependency_hold"` and the text as `summary`. Released clients show the summary only.
- `pending_reason` keeps its values. A hold is shown before it.
- `WorkNotStartedIssue.reason` keeps its values. "Label missing" is `dispatch_label_missing`, which exists. An issue with links and no label shows both.
- `state` is `held` when `pending_dispatch_allowed()` refuses the item because of the hold. A finished item has no `dependencies`.
- A started item with a new open link has `state: "warning"`, text "Started before #123 was linked".
- **Hidden blockers:** the title, number and address are sent only if the reader may see a repository scope of that name in this factory. Otherwise `hidden: true` and the text "Waiting for an issue in another repository". For a signed-in user: any scope of the factory. For a Supervisor: a scope of its teams. Hide in the service, not in the web app. Attention texts are built for each reader by the same rule. `status_note` and health findings are stored once for all readers, so they always use the hidden text for a blocker in another repository.

**Tests to write first:** one per reason, with and without a work item; `test_unlabelled_issue_shows_label_and_blocker`; `test_warning_for_started_item`; `test_hidden_blocker_is_not_in_the_response` (search the raw JSON for its number and title); `test_supervisor_sees_less_than_a_user`; `test_old_fields_are_unchanged` against a recorded v4.6.1 response.

**Removal probe:** the visibility filter.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(work): say what an item waits for`

## D16: Reasons in the Work table and the attention list

**Depends on:** C5, D15.

**Files**
- Modify: `frontend/src/types/factory.ts`, `agentTeams.ts`; `components/WorkTable.tsx:16-60,137-145`; `components/WorkResults.tsx:97-126`; `components/overview/needsYou.ts` (beside the CI rows, `:97`); `pages/WorkDetailPage.tsx`; `waitingActor.ts`
- Test: `frontend/tests/work-list.test.tsx`, `overview.test.tsx`; `frontend/e2e/lane-a/work-list.spec.ts`; seed in `scripts/e2e/scenarios.py`

- The state column shows the text from the API. One component `DependencyReason` draws it for work items and not-started issues, with a link per blocker. Text and an icon, not colour alone.
- Several blockers: "Waiting for #12, #14 and 3 more". The details page lists all.
- The attention rows come from `dependency_problems`. A cycle is one row. The link goes to the item, or to the issue on GitHub when there is no item.
- A field that is absent changes nothing: an older controller shows today's page.

**Tests to write first:** each reason; a hidden blocker has no link; a cycle is one row; two teams with the same issue number have two keys; keyboard focus on blocker links; 390 px.

- [ ] Write the tests, see them fail, implement, run `npm test`, `npm run lint`, `npm run build` and the e2e spec
- [ ] Commit `feat(web): show why work waits`

---

# The chain view (#2142, second part)

## V1: Static mockup of the chain view

**Depends on:** nothing. **V4 starts only after the Director approves it in the issue.**

**Files:** Create `docs/superpowers/mockups/v4.7/chain-view.html`, `README.md` and `png/`. Same rules as `docs/superpowers/mockups/v4.6/README.md`: one static page, tokens from `frontend/src/index.css`, invented data, a `?state=` list, `?theme=dark`, `?chrome=0`.

**States to show:** 12 issues in three lanes; 60 issues; delivered issues folded; a selected station; problems on top (a cycle of three, a cancelled blocker, links not read); outside blockers, one of them hidden; no campaign; the choice between two repositories; a reading with its age. Each at 390 and 1440 px, light and dark.

It must answer: where the strip with the longest chain sits on a phone; how a thick line differs from a selected one; the symbol and text of each state; where the details of a selected station appear. The colours follow the roles in the root `CLAUDE.md`: teal for delivered and under way, amber for attention, orange for the selection.

- [ ] Build the page and the pictures; check that no real name, address or repository is in them
- [ ] Commit `docs(mockup): the chain view`; ask the Director in the issue

## V2: Compute the chain

**Depends on:** D5.

**Files:** Create `app/services/campaign_chain.py` (pure, no database, no GitHub). **Test:** `tests/factory/test_campaign_chain.py`

```python
ChainState = Literal["delivered", "under_way", "ready", "blocked", "label_missing", "needs_attention"]

@dataclass(frozen=True)
class ChainIssue:
    key: IssueKey; title: str; labels: tuple[str, ...]
    states: frozenset[ChainState]; delivered: bool
    owner: str | None; work_item_id: int | None
    links: IssueLinks

def build_chain(issues: Sequence[ChainIssue], lanes: Sequence[str], holds: Mapping[IssueKey, Hold]) -> Chain
```

- **Shown state:** the last one of the list above that applies. `states` keeps all.
- **Columns:** the longest path from a start, over links between the placed campaign issues. Start = 0. Delivered issues have a column too.
- **Lanes:** the lane labels in the order of the team's slots, without repeats. An issue with several takes the first in that order. An issue with none goes to the lane "Other", last. Without lane labels there is one lane.
- **Rows:** issues in one column and lane are stacked by number.
- **Not placed:** issues in a cycle, and all issues behind them. They are in `problems` with their numbers. Every campaign issue is in `stations` or in `problems`, never in neither.
- **Outside blockers:** not done and not in the campaign, once each, in a separate list with the issues they hold. They get no column and do not count.
- **Longest remaining chain:** the path with the most undelivered issues. A delivered issue in between has weight 0 and stays on the path; delivered issues at its ends are cut. Equal length: compare the two lists of numbers, the lower one wins. Zero undelivered: an empty chain. Unplaced issues are not in it, and `longest.incomplete` is true when there are any.
- Work through the graph in topological order. 1,000 issues with 5,000 links must take less than a second.

**Tests to write first:** a line, a diamond, two separate chains, a join; `test_delivered_in_the_middle_joins_but_does_not_count`; `test_tie_takes_the_lowest_numbers` (shuffled input, same output); `test_state_precedence` (every pair); `test_lane_order_and_several_labels`; `test_cycle_and_what_is_behind_it_are_listed`; `test_every_issue_appears_exactly_once` (random graphs); `test_outside_blocker_is_drawn_once`; `test_large_graph`.

**Removal probe:** the "exactly once" test fails when the list of issues behind a cycle is dropped.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(chain): compute columns, lanes and the longest chain`

## V3: The chain API

**Depends on:** D15, V2.

**Files**
- Create: `app/services/campaign_chain_service.py`
- Modify: `app/api/v1/factory.py` (beside `:539`), `app/api/v1/read_authority.py:85-130`, `app/models/factory_schemas.py`
- Test: `tests/factory/test_campaign_chain_api.py`; extend `tests/users/test_supervisor_reads.py`

`GET /api/v1/factory/campaigns/{campaign_id}/chain?scope_id=`. Authority `user`, and `SUPERVISOR_READS` with `_CAMPAIGN`, like `/snapshot`. It reads the database only. Shared and cached per reader with `_shared_projection`.

**Response** `CampaignChainResponse(FactoryEnvelope)`:
- `campaign: {id, selector, status}`; `repositories: [{scope_id, repository}]`; `scope_id` (null when the team has several and none was chosen: then the rest is empty);
- `note` (as in C3), `observed_at`, `links_read_at` (the oldest);
- `lanes: [str]`; `stations: [{issue_number, title, url, column, lane, row, state, states, owner, work_item_id, reason?, waits_for: [int], outside: [str]}]`;
- `links: [{from, to, longest: bool}]`;
- `outside: [{id, hidden, repository?, issue_number?, title?, url?, reason, holds: [int]}]`;
- `longest: {issue_numbers, length, incomplete}`;
- `problems: [{reason, text, issue_numbers, blocker?}]`; `unplaced: [{issue_number, title, url, state, problem}]`.

**Facts**
- Issues: the stored reading, with departures as in C3. States: the partition, the stored hold, the labels.
- An issue is `delivered` by the partition. A campaign issue that is closed as completed without a delivery is drawn as `delivered` too, because rule 4 calls it done; `states` and the details say "closed without a delivery".
- `ready`: labelled, no hold, not started.
- A delivered issue that was reopened and holds others (`blocker_reopened`) also has `needs_attention`, so that state is shown. It still does not count in the longest chain.
- Codes: `404 resource_not_found` for an unknown campaign or a retired team; `422 invalid_filter` for a scope of another team. GitHub being down never gives an error.
- Hidden outside blockers follow D15's rule. `id` is `outside-1`, `outside-2`, never the number.

**Tests to write first:** `test_two_repositories_ask_for_a_choice`; `test_no_reading_yet`; `test_never_calls_github`; `test_chain_and_work_page_agree_on_states`; `test_reopened_delivered_blocker_needs_attention`; `test_hidden_outside_blocker` (raw JSON); `test_scope_of_another_team`; `test_authority`; `test_cache_is_not_shared_between_readers`.

**Removal probes:** the scope check; the hidden blocker.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(chain): serve the chain of a campaign`

## V4: The chain view: graph, strip and problems

**Depends on:** D16, V1 approved, V3.

**Files**
- Create: `frontend/src/features/factory/components/chain/ChainView.tsx`, `ChainGraph.tsx`, `ChainStrip.tsx`, `ChainProblems.tsx`, `chainLayout.ts`
- Modify: `frontend/src/features/factory/pages/WorkPage.tsx:76-104`, `filterHelpers.ts`, `rememberedWorkFilters.ts`, `frontend/src/types/factory.ts`
- Test: `frontend/tests/chain-view.test.tsx`

- A "Table | Chain" switch beside the scope choice. The address keeps it as `view=chain`; no new route. `view` is not sent to the work-items request and does not reset the filters.
- Without a campaign: "This team has no campaign." A team with several repositories: a choice, kept as `scope_id`.
- No graph library. `chainLayout.ts` turns column, lane and row into positions. The lines are one SVG behind the stations; the stations are HTML buttons in reading order.
- Each station: number, title (two lines at most), symbol, state text, owner while under way.
- The strip: "Longest remaining chain: 5 issues" with its numbers, and "This counts issues, not time."
- Problems and unplaced issues are above the graph, as text with links.
- The age of the reading when it is old, with the words of C5.
- Refresh with the page's normal interval. A refresh keeps the scroll position.

**Tests to write first:** switch and address; back button; empty states; every station and unplaced issue is on the page; state text, not only colour; `chainLayout` positions for a fixture; a hidden outside blocker has no link; titles with markup are shown as text.

**Must not change:** the table, its filters and its remembered choices.

- [ ] Write the tests, see them fail, implement, run `npm test`, `npm run lint`, `npm run build`
- [ ] Commit `feat(web): the chain view`

## V5: The chain view: selection, fold, phone and browser tests

**Depends on:** V4.

**Files**
- Modify: the `components/chain/` files; create `chainSelection.ts`
- Create: `frontend/e2e/lane-a/chain-view.spec.ts`; modify `frontend/e2e/feature-map.json` (`/work`), `scripts/e2e/scenarios.py`, `scripts/e2e/seed.py`
- Test: `frontend/tests/chain-selection.test.tsx`

- Selecting a station marks everything before and after it, and shows "Waits for" and "Holds" with links. Escape clears it. The state is announced with `aria-pressed` and a live text.
- Keyboard: Tab enters the graph once; arrow keys move by column and row; Enter selects.
- "Hide delivered" folds them. Links are drawn through folded issues, with their number on the line. The longest chain does not change.
- Phone: the graph scrolls sideways inside its own box, the page does not. The strip and the problems stay in place.
- Respect `prefers-reduced-motion`.

**Browser tests:** a seed with 60 issues in five lanes, one cycle and two outside blockers. At 390 and 1440 px, both themes: no station covers another (compare boxes), no page-wide horizontal scroll, text contrast, selection by keyboard only, fold and unfold, the choice of repository. Read the numbers from the real page, not from a picture.

- [ ] Write the tests, see them fail, implement, run `npm test` and the e2e lane
- [ ] Commit `feat(web): select, fold and read the chain on a phone`

---

# Release

## U1: Checks before upgrading and before going back

**Depends on:** D12.

**Files**
- Create: `app/cli/dependencies.py`; modify `scripts/synth-city` (a command beside `doctor`, `:6-23`)
- Create: `docs/guide/dependencies.md`; modify `docs/features/repositories.md`, `docs/features/agent-teams.md`, the docs navigation
- Test: `tests/installation/test_dependencies_cli.py`

**`synth-city dependencies before-upgrade [--json]`**
- It runs from the **new** source against the **old** database, read-only, with `_read_only_engine` from `app/cli/doctor.py:29`. The old database has none of the new columns or tables. So it uses only the column-selecting loaders of D4 and D5, `prove_merges(..., store=False)`, and D7's backfill rules instead of `first_brief_at`.
- For each enabled scope: the complete ready list, the links, the done rules, with the factory's own `github_token`. It runs in the environment of the service, or it says that the credential is missing.
- Output per repository: the issues that would be held, the reason, the blockers, and whether the item is waiting now. Also the pending "waiting" marks.
- It writes nothing, neither in the database nor on GitHub.
- Exit codes: 0 complete, nothing held; 1 complete, some held; 2 a reading failed or the credential is missing. One failed repository makes the whole result 2, and the others are still listed.

**`synth-city dependencies before-downgrade [--json]`**
- It reads the current database and the ready list, and lists the held items with their links, and old marks. It says that dispatch must be paused first and exits 2 when a team is not paused. **Paused means `dispatch_paused` with autonomy on.** With autonomy off no poll runs and nothing is withdrawn, so that is exit 2 as well.
- It prints, for each held issue, the label to remove. It does not remove it.
- After the labels are gone, let one v4.7 poll withdraw the items (D8), then run it again. Exit 0 means that no held item is left. Exit 1 lists the ones that are left, and whether their label is still there. Going back earlier makes the older controller ask for attention for each of them.

**Documentation:** how to link, label everything at the start, split by hand, change an order, what each reason means and what to do, the 1,000-issue limit, what the factory asks GitHub for. No "v4.8" promises.

**Tests to write first**
- `test_runs_on_a_v461_database`: a database made from the v4.6.1 schema; it is unchanged afterwards (compare the file's hash).
- `test_lists_what_the_first_poll_then_holds`: the check and D9 give the same issues for the same facts.
- `test_unreadable_links_fail_the_check`, `test_missing_credential_fails`.
- `test_downgrade_lists_held_items_until_a_paused_poll_withdraws_them`, `test_downgrade_refuses_when_autonomy_is_off`.
- `test_a_v461_controller_opens_the_upgraded_database`: the old models read and write a row.

**Removal probe:** exit 2 for a failed reading.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(cli): check dependencies before an upgrade or a downgrade`

## K1: Released clients read the new responses

**Depends on:** C4, D15. **Team: clients.** Tests only. If one fails, the backend item is wrong, not the released client.

**Files:** `clients/synth/internal/factory/campaign_test.go`, `teams_test.go`; `clients/mobile/test/teams_client_test.dart`, `work_client_test.dart`; shared JSON under `backend/tests/fixtures/v47_wire/`, written by a backend test.

**Facts to hold**
- Go: `available` needs a `not_started_count` (`campaign.go:195-198`). It says "no work remaining" when all groups but done are zero and the backlog is known (`internal/tui/campaign_view.go:72-80`).
- Flutter: the team card uses `in_scope_count` (`lib/team_models.dart:161-179`); the Work page needs the key `in_scope` (`lib/work_items.dart:161-173`) and reads `display_state.kind`.

**Tests:** one unread repository → "backlog unknown", never "no work remaining"; before the first reading; a finished count with uncertain issues; a held item; a not-started issue with a reason; a summary with `dependency_problems`. Run them against the decoder code of the v4.6.1 tag as well.

- [ ] Write the fixtures and tests, run `go test ./...` and `flutter test`
- [ ] Commit `test(clients): released clients read v4.7 responses`

## T1: The end-to-end trial

**Depends on:** D13, D16, U1, V5.

**Files:** Create `scripts/e2e/dependency-trial.md` (the steps and the result) and `scripts/e2e/dependency_trial.py` (sets up and watches). Extend `tests/agent_teams/test_dependency_chain.py` with the same story on fakes.

**Part 1, automatic, in the backend suite:** four issues in a line, all labelled, the real poll, dispatch and git worktrees, a fake GitHub and a fake launcher. A → B → C → D. While B runs, C is split by hand: C1 and C2 are created, C is linked as blocked by both, the label leaves C. After each merge the next poll starts exactly the next item. D starts only after someone closes C. Restart the service objects between two polls. At every step the Overview, the Work page and the chain show the same count.

**Part 2, by hand, once:** an isolated instance (`scripts/e2e-instance.sh` runs no dispatch, so use a separate installation) with a private test repository and real agents. The same story. Also:
- move the test branch back once after a merge: the waiting item does not start, and says why;
- take the label off a waiting item and put it back;
- add a cycle and remove it;
- run `before-upgrade` on a v4.6.1 copy, upgrade, and compare with the first poll;
- run `before-downgrade` and go back to v4.6.1.

**Passes when** no person marks an issue ready, retries an item or tells the Leader about an order, apart from the split and the closing of C. Record times, screenshots and request counts. Watch the REST and GraphQL use over one hour.

Do not write names of hosts, people, accounts or private repositories into the result.

- [ ] Write part 1, run it; do part 2 and record it
- [ ] Commit `test(dependencies): the four-issue chain`

---

# Coverage

| The spec asks for | Item |
|---|---|
| Stored reading, outcomes, 1,000 limit | C1 |
| Own job, budget, paused teams, finishing | C2 |
| One partition, returned issues, uncertain, old fields | C3, C4, C5, K1 |
| Complete ready list, no read per item | D3 |
| GraphQL links and limit | D1, D2 |
| Done rules, merge commits, old and deleted records | D4, D5 |
| Check 1, stored hold, no builder and no place | D9 |
| Check 2 | D10 |
| Check 3 | D11 |
| Started moment, warning | D7, D15 |
| Quiet withdrawal, repository change | D8 |
| Existing marks | D12 |
| Leader instructions | D13 |
| Cycles, attention, health | D14 |
| Reasons without the graph | D15, D16 |
| Chain | V1–V5 |
| Upgrade and downgrade | U1 |
| Trial | T1 |

# Decisions where the spec is silent

The spec is silent, unclear or different from the code here. All points are decided.

1. **A delivered issue that is open again.** By rule 3 alone, a reopened issue whose merge is in the branch would count as done. *Decided, confirmed by the Director on 2026-12-23:* an issue that GitHub reports as reopened holds (rule 2a) until it is closed as completed again and its merge is in the branch. One that merely stayed open after its merge does not hold. Work that has already started carries on.
2. **Several deliveries of one issue.** *Decided:* the newest delivery decides. If all had to be in the branch, one early merge to a wrong branch would hold the others for ever.
3. **An item ended as "superseded".** It ends as `cancelled` and has no delivery record, but its end event has the replacing pull request and its merge commit (`github_end_stopped_item_service.py:50-72`). For an issue that was split by hand, that is the pull request of one part only. *Decided:* a superseded end event never makes an open issue done. When the issue is closed as completed, its merge commit must also be in the base; otherwise `merge_not_in_base`. So rule 4 cannot release work whose code is in another branch.
4. **An issue closed before its item started.** Without a milestone, today's dispatch starts it, because it reads only the label. The spec speaks only of the label. *Decided:* withdraw it quietly, with the reason `issue_closed` (in D8).
5. **A stopped item marked "waiting for" whose dependency is done.** Today it stays out of the attention list, and after D13 no Leader is told to retry it. It can be forgotten. *Decided:* when the dependency is done by the same rules, show it in the attention list again with "#123 is done. This item can be retried." (D12)
6. **A milestone move and return.** The issue gets a new work item. *Decided:* it is not started, and links hold it. The spec only says that "started" survives a retry.
7. **Where the poll asks whether a merge is in the branch.** The spec says only that check 3 uses no request. *Decided:* REST, once per exact pair of commits (D5). Local git would need a fetch in every poll. The two can disagree about the default branch; D11 finds that.
8. **The request budget.** The spec gives no number. *Decided:* 600 an hour, with 1,000 left for dispatch. A campaign of 100 issues costs 2 to 3 requests per reading, so about 180 an hour. A campaign near the limit of 1,000 issues is then read less than once a minute.
9. **GraphQL cost.** The spec says 3 points for 100 issues; one measurement gave 1. Nothing depends on it. T1 measures it again.
10. **`queued_count` for released clients.** Marked items are in no old count today. "Fields keep their meaning" and "the total is the sum" cannot both hold for them. *Decided:* include them, so that the clients' bars are right.
11. **`in_scope_count` with uncertain closed issues.** It is `null` today. *Decided:* the total. The number beside it is only in the new field.
12. **A team without a campaign record** but with a milestone or parent issue. The spec speaks of campaigns. *Decided:* keep today's reading for it, only while its automation runs. "No campaign scope set" is for teams with none of the three.
13. **A withdrawn item** has the status `cancelled`, as history. *Decided:* no new status, because released clients do not know it. The audit event says "withdrawn".
14. **A design accepted without a merged pull request.** It has a delivery record with an artifact but perhaps no merge. *Decided:* rule 3 applies only to a delivery with a merged pull request; others go to rule 4, as the spec says for design work.
15. **A campaign issue closed as completed without a delivery.** The count leaves it out, but as a blocker it is done. *Decided:* draw it as delivered in the chain and say so in its details. It never counts in the longest chain.
16. **Who may see an outside repository.** Signed-in users can read the work of all teams, so for them it means "a repository of this factory". *Decided:* as in D15.
17. **A renamed or moved repository.** Links carry the new name, old records the old one. Rules 2 and 3 then do not match, and rule 4 could release the item. *Decided:* accept it for v4.7, let D3's finding name a renamed repository, and document it.
18. **More than 1,000 ready issues.** The spec gives the limit only for the count. *Decided:* the poll starts nothing and says so.
19. **The Leader's assessment values `dependency_blocked` and `waiting_for_prerequisites`.** They are advice and hold nothing. *Decided:* keep them in v4.7, because running agents use them.
20. **The text of issue #2142** describes an older idea in places. *Decided:* add a line to the issue that the approved design replaces it.
21. **The Work page of a finished campaign.** Today it asks GitHub again. The spec says that the job replaces this reading, and that the job runs only while a campaign is active or finishing. *Decided:* each campaign keeps its last stored reading, so "one per repository scope" becomes one per scope and campaign (C1). Campaigns that finished before the upgrade show their recorded items and no total.
