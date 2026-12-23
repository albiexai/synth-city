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
    "merge_unproven",               # a factory pull request whose outcome, commit or comparison is not known
    "blocker_reopened",             # delivered by this factory, then opened again
    "blocker_cancelled",            # closed as not planned or as a duplicate, also after a delivery
    "blocker_unknown",              # fewer links than the count, or an unreadable blocker
    "repository_unresolved",        # the factory has records under a name that it cannot match to a repository
    "links_unread",                 # the links of this item could not be read
]
```

If an item has several reasons, the item-level reason is the first of: `links_unread`, `blocker_unknown`, `repository_unresolved`, `blocker_cancelled`, `blocker_reopened`, `merge_unproven`, `merge_not_in_base`, `blocked`. The details keep every blocker with its own reason.

| Reason | Text | Who acts |
|---|---|---|
| `blocked` | "Waiting for #123" | nobody |
| `merge_not_in_base` | "#123 is merged, but not in `<branch>`" | attention |
| `merge_unproven` | "The merge of #123 cannot be proven" | attention |
| `blocker_reopened` | "#123 was reopened" | attention |
| `blocker_cancelled` | "#123 was cancelled. Remove or replace the link" | attention |
| `blocker_unknown` | "Blocked by an issue that cannot be read" | attention |
| `repository_unresolved` | "The repository of #123 was renamed or moved, and its records cannot be matched yet" | attention |
| `links_unread` | "Links not read" | health finding |

Three more reasons exist only for display and never hold an item: `cycle` (D14a), `label_missing` and `dependency_done` (D14b). The issues of a cycle hold each other as `blocked` anyway.

For a blocker in another repository the text uses `owner/name#123` for a reader who may see it, and "Waiting for an issue in another repository" for everyone else (D15a).

**One evaluation result.** `Evaluation` (D5a) is the only form of a decision. The poll, the second check, the assignment, the display and the upgrade check all make it with the same function. They differ only in how fresh their facts are and in what they may do with it. **A display decision never authorises a start.**

**The gate.** `DependencyGate` (D9) is an object that the scheduler, the watcher and the dispatcher take as `dependencies: DependencyGate | None = None`. Production passes `None` until D17, and with `None` they do exactly what v4.6.1 does, including the fresh read of each pending issue before dispatch and the limit of the first page. D9 to D12 put their hooks behind it and test them with a gate. **D17 switches production over in one item** and removes the `None` branch. There is no setting for it. So every intermediate merge is safe to run.

## Review Focus

1. A blocker merges, the poll says "free", then the base branch is moved back before the workspace is prepared. The item must not start. (D11)
2. After the claim and before the brief, another team starts work on the blocker, or a newer delivery is recorded. The brief must not go out. (D10b)
3. GraphQL answers HTTP 200 with a rate-limit error. Items with links wait, items without links start, and no other GraphQL user keeps sending. (D1, D2, D10a)
4. The brief is stored and the controller stops before the launch. The item must count as started and must not be sent again. (D7a)
5. A failed check must leave no occupied builder, no leased workspace and no living push credential. (D7c, D10a, D11)
6. A blocker was merged into another branch and then closed as completed by the factory. It must not be done by rule 4, also when its pull request was not read yet and its team was deleted. (D4b, D5b)
7. One of two repositories has never been read. No released client may say that no work remains. (C3b, K1)
8. A held item loses its label, or its issue is closed, while its team is paused. It must be withdrawn. (D3, D8)
9. A retried item carries an old "waiting" mark. It must not start after the upgrade, also when its first new attempt found no workspace. (D12)
10. A slow poll ends after a newer one. It must not clear the newer hold. (D9)
11. A reply to a close request is lost, and someone reopens the issue. The factory must not close it again. (D4d)
12. A limited reader gets no name, title or number of an outside issue, also from a cached answer made for another reader. (D15a)

## Item map

"Depends on" names what an item really needs. Items that only touch the same file are in the next table: either order works, and the later PR rebases.

| Id | Title | Depends on | Lines | Team |
|---|---|---|---|---|
| C1 | Store the last complete campaign reading | — | 370 | main |
| C2a | One job reads campaigns, and today's pages use it | C1 | 400 | main |
| C2b | A request budget for the job | C2a, D1 | 200 | main |
| C3a | One partition and one membership rule | C1 | 320 | main |
| C3b | The count in the Overview response | C2a, C3a | 300 | main |
| C4 | The Work page uses the same count | C3b | 330 | main |
| C5 | Show the count and its notes on the web | C4 | 330 | main |
| D1 | GraphQL has its own rate limit | — | 270 | main |
| D2 | Read "blocked by" links | D1 | 380 | main |
| D3 | A complete reader for the ready list | — | 380 | main |
| D4a | Every merge path passes confirmed evidence | — | 330 | main |
| D4b | Delivery records and unresolved pull requests | D4a | 350 | main |
| D4c | Repository identity across a rename | — | 270 | main |
| D4d | A reopened issue is not closed again | D1 | 180 | main |
| D5a | The done rules and the evaluation | D2 | 320 | main |
| D5b | Facts and merge proofs | D4b, D4c, D5a | 380 | main |
| D6a | Store the links of the whole campaign | C2b, D2 | 320 | main |
| D6b | Display decisions for every campaign issue | D5b, D6a | 330 | main |
| D7a | "Started" means that the assignment Mail is stored | — | 370 | main |
| D7b | Decide what existing items had started | D7a | 320 | main |
| D7c | Release an unstarted reservation in one transaction | D7a | 280 | main |
| D8 | Withdraw an unstarted item quietly | D3, D7c | 270 | main |
| D9 | Evaluate and hold waiting items (gate off) | D3, D5b, D7c | 390 | main |
| D10a | Read the issue again before the start (gate off) | D8, D9 | 380 | main |
| D10b | Check the decision when the brief is stored (gate off) | D10a | 330 | main |
| D11 | Check the prepared workspace (gate off) | D10a | 280 | main |
| D12 | The existing "waiting" and "split" marks (gate off) | D10b, D11 | 380 | main |
| D17 | **Switch dispatch over** | D4d, D7b, D12 | 390 | main |
| D13 | Leaders stop keeping a dependency list | D14b, D17 | 270 | main |
| D14a | Cycles and the health finding | D6b, D9 | 300 | main |
| D14b | The attention list | D12, D14a, D15a | 360 | main |
| D15a | One projection that knows its reader | D5a | 290 | main |
| D15b | Reasons in the Work API | C4, D14a, D15a | 290 | main |
| D16 | Reasons in the Work table and the attention list | C5, D14b, D15b | 350 | main |
| V1 | Static mockup of the chain view (**Director approval**) | — | 250 | main |
| V2 | Compute the chain | D5a | 400 | main |
| V3 | The chain API | D15b, V2 | 330 | main |
| V4 | The chain view: graph, strip and problems | C5, V1 (approved), V3 | 400 | main |
| V5 | The chain view: selection, fold, phone and browser tests | V4 | 400 | main |
| U1a | The check before upgrading | D3, D5b, D7b | 330 | main |
| U1b | The check before going back | D17, U1a | 390 | main |
| K1 | Released clients read the new responses | D14b, D15b | 230 | clients |
| T1a | The four-issue chain, automated | C4, D14b, D17 | 380 | main |
| T1b | The rehearsal with real agents | D13, D16, T1a, U1b | 120 | main, by hand |

44 items, about 14,240 lines. Without V1–V5: 39 items, about 12,460 lines.

**Longest path:** D1 → D2 → D5a → D5b → D9 → D10a → D10b → D12 → D17 → D13 → T1b. **Eleven items, about 3,610 lines.** D17 → U1b → T1b (about 3,730 lines), D17 → T1a → T1b and D12 → D14b → D13 or D16 → T1b have the same number of items. D10b and D11 run beside each other. The count items, the chain items and D6a to D15b do not lengthen it. The chain view ends one item earlier (V5 is the tenth).

**If the chain view leaves v4.7,** drop V1–V5. No other item changes.

**No intermediate head of `release/v4.7` runs a live factory that dispatches.** The factory that builds v4.7 stays on v4.6.1.

### Items that touch the same files

No order is needed here beyond the item map. Two PRs that change the same function are not in review together.

| File | Items |
|---|---|
| `github_dispatch_service.py` | D7a, D7c, D9, D10a, D10b, D11, D12, D17, D13 |
| `github_watcher_service.py` | C2a (`:562-569`), D3, D8, D9, D17 |
| `github_dispatch_scheduler.py` | D9, D17 |
| `github_client.py` | C1, D1, D2, D3, D4a, D4c, D4d, D5b |
| `factory_audit_service.py`, `github_verification_service.py` | D4a, D4b |
| `github_workspace_service.py` | D11 |
| `agent_team_campaign_service.py` | C1, C2a, C3b, D17 (queue order) |
| `factory_projection_service.py` | C4, D15b, D17 (owner queue) |
| `agent_team_summary_service.py` | D14b |
| `models/database.py`, `app/database.py` | C1, D4c, D6a, D6b, D7a, D7b, D9 — one at a time across the whole campaign |
| `models/factory_schemas.py`, `frontend/src/types/*` | C3b, C4, C5, D14b, D15b, D16, V3 |
| `operations_health_service.py` | D4c, D11, D14a, D17 |
| `WorkPage.tsx`, `WorkResults.tsx` | C5, D16, V4, V5 |
| `main.py` (C2a), `route_authority.py` and `supervisor_caller.py` (D12), `read_authority.py` (V3), `scripts/synth-city` (U1a) | small additions; the sign-in and conversation plans change them too |

**Can start at once:** C1, D1, D3, D4a, D4c, D7a, V1. With two builders, one takes the D items on the longest path. C1 to C5 are useful without any other D item than D1.

---

# The exact count (#2621)

## C1: Store the last complete campaign reading

**Depends on:** nothing.

**Files**
- Modify: `app/services/github_client.py` — beside `list_label_issues` (`:431`); `_campaign_list` (`:340`) raises `GithubCampaignPaginationError("bound exceeded")` after `MAX_LIST_PAGES` (`:56`, 10 pages of 100)
- Modify: `app/models/database.py` — a table after `GithubMilestoneWait` (`:521`)
- Create: `app/services/campaign_reading_service.py`
- Test: `tests/agent_teams/test_campaign_reading.py`; extend `test_github_client.py`

**Schema** `campaign_backlog_readings`: `id`; `scope_id` FK `team_github_scopes.id` ON DELETE CASCADE; `campaign_key` int not null, the campaign id, or `0` for a team without a campaign record; **unique `(scope_id, campaign_key)`**, so that a finished campaign keeps its last reading when the next one starts; `target` text, the complete identity of what was selected; `issues` JSON, nullable; `observed_at` nullable (start of the complete reading); `attempted_at` (start of the last attempt); `outcome` (`complete`, `failed`, `not_found`, `too_large`) and `missing` (nullable text) of the last attempt.

One stored issue: `{number, title, state, state_reason, labels, milestone, total_blocked_by}`. `total_blocked_by` is `null` when GitHub did not send it.

**Interfaces**

```python
@dataclass(frozen=True)
class ReadingTarget:
    scope_id: int; campaign_id: int | None; owner: str; repo: str
    selector: str            # canonical, with its exclusion: "label:x", "milestone:y -label:z", or "" for a team with only a parent issue
    parent: IssueKey | None  # it is excluded from the result, so it is part of the identity
    @property
    def identity(self) -> str: ...      # repository in lower case, selector and parent

@dataclass(frozen=True)
class ReadingResult:
    outcome: Literal["complete", "failed", "not_found", "too_large"]
    issues: tuple[StoredIssue, ...] | None
    missing: str | None      # "milestone 'v4.7'" or "label 'x'"

async def current_targets(db, scope_ids=None) -> list[ReadingTarget]
async def fetch_selected(client, target) -> RawReading                 # GitHub's answer, not filtered for a scope
def select_issues(raw: RawReading, target) -> ReadingResult            # pull requests, parent issue and excluded label out
async def store_result(db, target, result, *, started_at: datetime) -> bool
async def load_readings(db, targets) -> dict[tuple[int, int], StoredReading]   # (scope_id, campaign_key)
```

- The two reading functions take the parsing out of `AgentTeamCampaignService._read_backlog` and `_milestone_backlog` (`agent_team_campaign_service.py:132-189`). What is selected does not change.
- **A label must exist.** Add `async def label_exists(self, owner, repo, name) -> bool` (`GET /repos/{owner}/{repo}/labels/{name}`, the name percent-encoded with `safe=""`; 404 → `False`; the answer's `name` must equal the requested one without regard to case). Check it before the issue list. A 404 for the repository is `failed`, not `not_found`: on a 404 the existing repository read decides which one it is.
- A milestone title that matches none is `not_found`. A title that matches two is `failed`.
- "bound exceeded" is `too_large`. Every other pagination error is `failed`.
- **`store_result` writes only for a current target.** It takes the writer lock, builds the scope's target again and compares `identity`. When it differs, nothing is written. So a slow reading of the old milestone can never replace the reading of the new one. A row with another `target` is replaced as a whole.
- **Two orders, kept apart.** The complete observation (`issues`, `observed_at`) is replaced only by a later start. The attempt (`attempted_at`, `outcome`, `missing`) is also replaced only by a later start. So an old success that ends late may fill in the issues, but it does not hide a newer "milestone not found". A result that is not complete never changes `issues`.
- `load_readings` returns a reading only when its `target` equals the asked identity. The reading of a finished campaign is asked for with the target that is stored in its row.

**Tests to write first**
- `test_complete_reading_survives_a_new_service_object`: the restart case.
- `test_older_reading_never_replaces_a_newer_one`: two readings end in reverse order.
- `test_slow_reading_of_the_old_target_writes_nothing` (parametrized: milestone, excluded label, parent issue, repository).
- `test_late_success_does_not_hide_a_newer_not_found`, `test_failed_reading_keeps_the_issues`.
- `test_reading_for_another_target_is_never_returned` (the same four cases).
- `test_one_answer_is_filtered_for_each_scope`: two scopes with the same milestone and different parent issues.
- `test_missing_milestone_is_named`, `test_renamed_label_is_not_an_empty_campaign`, `test_unreadable_repository_is_failed_not_missing`.
- `test_more_than_1000_issues_is_too_large`: the eleventh page is never requested.
- `test_missing_total_blocked_by_is_stored_as_unknown`.

**Removal probes:** the comparison with the current target; the later-start rule of the observation; the one of the attempt; the target in `load_readings`; the label check.

**Must not change:** `campaign_record_service.members` (`:334`), which finish and snapshots use; the output of the Overview (nothing reads the table yet).

- [ ] Write the tests, see them fail, implement, run `pytest tests/agent_teams/test_campaign_reading.py tests/agent_teams/test_github_client.py -q`
- [ ] Commit `feat(campaign): store the last complete reading`

## C2a: One job reads campaigns, and today's pages use it

**Depends on:** C1.

**Facts:** `summary` and `campaign_backlog` both call `_fresh_observations` (`agent_team_campaign_service.py:102-114,257-267`). The Work page uses the second one (`factory_projection_service.py:833-844`). If the cache goes and one of them stays, both pages fail. So both move here.

**Files**
- Create: `app/services/campaign_reading_job.py`
- Modify: `app/main.py` — enter the job beside `campaign_finish_poller()`, **only when `settings.test_instance` is off**
- Modify: `app/services/agent_team_campaign_service.py` — remove `_cache`, `_fresh_observations`, `_expires_at` and the read in `refresh_scope` (`:191-241`); keep the call of `campaign_upgrade_service.resolve_pending` as `resolve_upgrade_campaign(db, scope, client)`
- Modify: `app/services/github_watcher_service.py:562-569` — call only `resolve_upgrade_campaign`
- Modify: `app/services/test_instance_campaign_service.py:44-60` — drive `poll_once` of the job with the offline client; `app/services/github_offline.py` — the offline client answers `label_exists`
- Test: `tests/agent_teams/test_campaign_reading_job.py`. Move every caller of `refresh_scope` and `_cache`: `tests/factory/test_factory_api.py:159`; in `tests/agent_teams/`: `test_agent_team_campaign.py`, `test_campaign_upgrade.py:549,612`, `test_test_instance_campaign.py:263`, `test_factory_campaign_list.py:131`, `test_team_campaign_filters.py:136`

**The job**
- `class CampaignReadingJob: async def poll_once(self, *, client, sessions) -> None` and `@asynccontextmanager async def poller()`, shaped like `campaign_finish_service.poll_once` and `poller` (`:340`, `:355`).
- Targets: every scope of a team whose campaign is `active` or `finishing`, **whatever `scope.enabled`, `autonomy_enabled` and `dispatch_paused` say**. Teams without a campaign record but with a milestone or a parent issue keep today's rule (scope enabled and autonomy on), so an idle factory gets no new requests.
- Two scopes with the same repository and selector share **GitHub's answer**. `select_issues` then runs for each scope with its own parent issue and exclusion.
- A target is due when its last attempt started more than `github_dispatch_interval_seconds` ago. Oldest first, one at a time, 30 seconds each. No transaction is open during a request.
- `GithubRateLimited` ends the round and keeps the stored readings.

**The two consumers**
- `stored_observations(db, scopes)` returns the stored readings in the form that `_fresh_observations` has today, or `None` when one is missing. `summary` and `campaign_backlog` use it and keep their return values. The count rules stay as they are until C3b. The Work page keeps its own fallback to GitHub until C4.
- **Age:** `backlog_stale` becomes true after **three** intervals, from the wall-clock `observed_at`. Today it is one interval of a monotonic clock (`:347`). An old reading is still used. That is the point of #2621.

**Tests to write first**
- `test_reads_while_autonomy_is_off`, `test_reads_while_the_repository_is_disabled`, `test_reads_while_finishing`, `test_finished_campaign_is_not_read`.
- `test_overview_and_work_answer_from_a_stored_reading`: a new service object, both routes, no GitHub client. It is the test of this item's intermediate state.
- `test_old_reading_is_used_and_marked`.
- `test_poll_makes_no_campaign_request`: a poll with a counting client. `test_poll_still_resolves_the_campaign_of_an_upgraded_team`.
- `test_one_failing_scope_does_not_stop_the_others`.
- `test_shared_answer_is_read_once_and_filtered_twice`.
- `test_scope_changed_during_the_read_stores_nothing`.
- `test_test_instance_reads_offline_and_opens_no_socket`.

**Removal probes:** the filter for each scope; the state of the repository switch in the choice of targets.

**Must not change:** `_observe` in `campaign_finish_service.py`; how campaign health and snapshots read.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(campaign): read campaigns in their own job`

## C2b: A request budget for the job

**Depends on:** C2a, D1.

**Files:** `app/services/campaign_reading_job.py`; `tests/agent_teams/test_campaign_reading_budget.py`

- `CAMPAIGN_READING_REQUESTS_PER_HOUR = 600` and `CAMPAIGN_READING_RESERVE = 0.1` are constants, not settings.
- **The job counts the requests that it really sends,** in a sliding hour: label or milestone pages, issue pages, and the repository read after a 404. A small wrapper around the client counts them. No estimate from the number of issues.
- A reading starts when the hour has room for what this target cost last time (1 when that is not known), and when more than **a tenth of the credential's own limit** is left: `quota(authorization)` from D1. A fixed number would stop a credential with a small limit for ever.
- **Unknown quota does not block.** After its reset time a quota is unknown again. So a first reading always happens, at the latest after the reset.
- A target that must wait keeps its place in the order, and the round ends. A cheaper target does not overtake it for ever. Waiting is not a failed reading and writes nothing.

**Tests to write first**
- `test_every_request_is_counted`: a milestone on the second page, three issue pages, one 404 with its repository read.
- `test_spent_budget_waits_and_keeps_the_reading`, `test_waiting_target_is_the_next_one`.
- `test_low_quota_leaves_a_tenth`, `test_small_credential_gets_its_first_reading`, `test_quota_is_unknown_after_its_reset`.

**Removal probes:** the reserve; the count of the milestone pages; the reset.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(campaign): limit the requests of the reading job`

## C3a: One partition and one membership rule

**Depends on:** C1.

**Facts:** `departures()` takes a deferred issue out of the Overview for good (`agent_team_campaign_service.py:112-114,268-272`). The snapshot lets it back only with a later work item (`_campaign_readmissions`, `campaign_snapshot_service.py:998`). The Overview keeps the last row of an issue, whatever it is (`:281-289`). `delivery_evidence` (`campaign_progress_service.py:79`) has no end date, so a delivery in the next campaign counts in the last one.

**Files**
- Create: `app/services/campaign_partition.py` (pure), `app/services/campaign_membership.py`
- Modify: `app/services/campaign_snapshot_service.py:998-1017`, `app/services/campaign_progress_service.py:79`
- Test: `tests/agent_teams/test_campaign_partition.py`, `test_campaign_membership.py`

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

@dataclass(frozen=True)
class Membership:
    returned: frozenset[IssueKey]; departed: frozenset[IssueKey]; unverified: frozenset[IssueKey]

def membership(departures, admissions, selected, *, observed_at: datetime, cutoff: datetime, by_milestone: bool) -> Membership
```

- It uses `classify_progress` (`campaign_progress_service.py:28`) for done, remaining, closed and uncertain. Do not write a second rule.
- Order for a remaining issue: a `split` or `waiting` mark → `held_or_queued`; `escalated` or `failed` → `attention`; `dispatched`, `verifying`, `ready_for_review`, `awaiting_human_review` → `under_way`; `pending` → `held_or_queued`; no current row, or a `cancelled` one → `not_started`. An unknown status → `attention`, so that the sum stays complete.
- `rows` are only **current** rows: `milestone_replaced_at IS NULL`.
- **Returned issues, one rule for the Overview, the Work page and the snapshots.** The latest departure up to `cutoff` decides. `superseded` is never undone. A `deferred` issue is back when a reading up to the cutoff selects it, and either a work item was admitted after the departure, or, in a milestone campaign, the reading itself began after the departure. The second case is new for snapshots (decision 24). What the snapshot calls unverified today stays unverified.
- `delivery_evidence` gets an optional `until`. Current campaigns pass nothing. For a finished campaign the caller passes its end, for deliveries and for work rows.
- **The coverage rules of the retrospectives do not change:** which repositories are readable, and when a snapshot says "partial".

**Tests to write first**
- `test_groups_sum_to_the_total`: over every dispatch status, with and without a mark.
- `test_replaced_escalated_row_is_not_attention`: a replaced `escalated` row and an open issue → `not_started`. A replaced `cancelled` row would prove nothing, because it gives the same group either way.
- `test_replaced_row_does_not_hide_the_current_one`: an old `escalated` row and a new `pending` one, in both orders.
- `test_issue_is_back_with_a_later_work_item`, `test_milestone_issue_is_back_without_one`, `test_label_issue_without_one_stays_out`, `test_superseded_issue_stays_out`, `test_reading_older_than_the_departure_changes_nothing`.
- `test_partition_equals_the_snapshot_for_the_same_facts`: one fixture with a returned issue, both paths; done, in scope and closed are equal.
- `test_delivery_after_the_end_does_not_count`.

**Removal probes:** the current-row filter; the start of the reading against the departure; `until`.

**Must not change:** `test_campaign_snapshot.py` passes unmodified. If one of its tests contradicts decision 24, stop and ask.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(campaign): one rule for what a campaign contains`

## C3b: The count in the Overview response

**Depends on:** C2a, C3a.

**Files**
- Modify: `app/services/agent_team_campaign_service.py:243-362` (`summary`, `campaign_backlog`), `app/models/factory_schemas.py:458` (`TeamCampaignSummary`)
- Test: extend `tests/agent_teams/test_agent_team_campaign.py`

**New fields,** all optional:
- `counts: {done, under_way, attention, held_or_queued, not_started, total}`: the five groups for the repositories that are known. `not_started` is here also when the old field is `null`.
- `backlog_note`: `reading`, `no_scope`, `partial`, `not_found`, `too_large` or `failed`. `failed` means that an attempt failed and there is no reading at all.
- `backlog_repositories: [{scope_id, repository, state: read|unread|not_found|too_large, missing, observed_at, stale}]`. A repository with an old reading and a newer `not_found` has both: its count and the missing name.
- `uncertain_closed_count`.

**Old fields**
- `backlog_state` is `available` only when every selected repository has a stored reading. Then `in_scope_count` is the total, also when `uncertain` is not empty, and `not_started_count` is a number.
- With one repository unread: `backlog unavailable`, and `in_scope_count` and `not_started_count` are `null`. The other old counts cover what is known.
- `queued_count` is the `held_or_queued` group. Today marked items are in no old count, so the bar is short by them. `dispositions` stays as it is.
- `backlog_observed_at` is the oldest reading.
- `no_scope`: no campaign record, no milestone and no usable parent issue. `reading`: there is something to select, and no attempt has ended.

**Tests to write first**
- `test_one_unread_repository_is_named_and_the_known_groups_stay`: also asserts `counts.not_started` and the old fields.
- `test_unmatched_delivery_gives_a_number_beside_the_total`.
- `test_old_reading_keeps_the_count_and_live_merges_move_it`: a day-old reading and a new delivery.
- `test_returned_issue_is_counted_once`.
- `test_note_reading_then_no_scope`, `test_missing_milestone_with_an_old_reading_keeps_the_count`.
- `test_filters_keep_the_sum`: by repository and by harness, as `test_team_campaign_filters.py` does today.

**Removal probe:** the unread-repository rule for `backlog_state`.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(campaign): count every issue once`

## C4: The Work page uses the same count

**Depends on:** C3b.

**Files**
- Modify: `app/services/factory_projection_service.py` — `_campaign_work_scope` (`:816-869`), `_not_started_issues` (`:872`), the row selection in `work_list` (`:767-772`)
- Modify: `app/models/factory_schemas.py:295` (`WorkCampaign`)
- Test: extend `tests/factory/test_factory_api.py`; create `tests/factory/test_work_campaign_count.py`

**Behaviour**
- Remove the live fallback `campaigns.members(...)` (`:838`) here, together with its replacement, and with it the 8-second wait and the 500 `projection_failed`. The route makes no GitHub request.
- Without a reading: `200`, the rows of the campaign's team that the filter selects, `campaign.in_scope = null` and `campaign.note = "reading"`. With one repository unread: the known part and the note.
- Select by issue **and** current row. Today an issue with an old, replaced row appears twice, so `total` can exceed the count. History stays visible in the "All time" scope and on the item page.
- `WorkCampaign` gains optional `counts`, `note`, `repositories`, `uncertain_closed_count` and `observed_at`, with C3b's types. `in_scope` and `done` come from C3a's partition.
- An open issue whose only row is `cancelled` appears under `not_started`.
- `not_started` is complete for the known repositories. Its length equals the `not_started` group.
- **A finished campaign is no longer read.** It uses its own last stored reading (`campaign_key`), and its deliveries and rows up to its end (C3a). One that finished before the upgrade has no reading. It then shows the team's items with a delivery or a departure in its period, with `in_scope = null` and `note = "not_recorded"`. See decision 21.

**Tests to write first**
- `test_work_page_answers_when_github_is_down`: a client that raises on every call and is never called.
- `test_work_overview_and_team_row_show_the_same_total`: one database, three routes.
- `test_replaced_rows_are_not_counted_twice`, `test_not_started_list_matches_its_group`.
- `test_finished_campaign_keeps_its_own_reading` after the next campaign has started.
- `test_delivery_in_the_next_campaign_does_not_change_the_last_one`.
- `test_campaign_finished_before_the_upgrade_says_not_recorded`.
- The existing Supervisor read tests stay green.

**Removal probes:** the end date of a finished campaign; the current-row filter in the list.

**Must not change:** the order, the cursor and the `counts` object of the Work list itself; `403`/`404`/`422` answers.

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

- The total is `counts.total` when present. An older controller sends no new field: keep today's texts then, including "backlog unknown".
- **"No campaign scope set" belongs on the team's row.** `campaignShown` hides an idle team without a campaign, and the row then says "No active campaign" (`TeamRows.tsx:16`). `TeamRows` looks at `backlog_note === "no_scope"` before it asks `campaignShown`. The card stays hidden for such a team.
- The bar uses `counts`. It keeps its hatched end when `backlog_state` is not `available`.
- "backlog unknown" never appears when `backlog_note` is present.

**Tests to write first:** one per table row; `test_idle_team_without_a_scope_says_so_on_its_row` and shows no card; `test_old_controller_keeps_its_texts`; `test_card_row_and_work_page_agree` from one fixture; the bar's parts sum to the total; 390 px without horizontal scroll.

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
- `quota(authorization, *, resource="core") -> Quota | None` with `Quota(limit, remaining, reset_at)`. After `reset_at` it returns `None` (unknown). C2b and D6a use it.
- `_before_request` and `_after_response` handle `POST https://api.github.com/graphql`.
- `async def _graphql(self, query: str, variables: dict, *, token=None) -> dict` in the client: one place that sends, checks the endpoint, reads `errors`, records `RATE_LIMITED` with the reset header (or 60 seconds without one) and raises `GithubRateLimited`. Other `errors` raise `GithubGraphqlError(GithubClientResponseError)`. Both existing methods use it and keep their results: `get_commit_status_requirements` still skips a batch with errors other than the limit; `mark_pull_ready_for_review` still raises `httpx.HTTPStatusError` for its callers.
- `polling_status()` and `work_item_note()` (`:199`, `:217`) keep describing REST only.

**Tests to write first** (all through an HTTP transport, not a fake client)
- `test_graphql_200_with_rate_limited_error_sets_the_cooldown`, `test_no_graphql_request_during_the_cooldown`, `test_graphql_200_with_other_errors_raises`.
- `test_graphql_limit_does_not_stop_rest`, `test_rest_limit_does_not_stop_graphql`, `test_secondary_limit_stops_both`.
- `test_quota_is_unknown_after_the_reset`.
- `test_status_observation_keeps_its_rest_rows_when_graphql_is_limited`: `github_check_history_service.py:140-163` catches it.
- `test_ready_mark_keeps_its_error_type`. Only tests call `mark_pull_ready_for_review` today, so no controller path changes.

**Removal probes:** the HTTP 200 body check; the resource part of the key.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(github): respect the GraphQL limit`

## D2: Read "blocked by" links

**Depends on:** D1.

**Files**
- Modify: `app/services/github_client.py`
- Create: `app/services/issue_links_service.py`
- Test: `tests/agent_teams/test_issue_links.py`

**The query:** one GraphQL request per 100 issues, by alias:

```graphql
query($o: String!, $n: String!) { repository(owner: $o, name: $n) {
  i123: issue(number: 123) { number
    issueDependenciesSummary { totalBlockedBy }
    blockedBy(first: 50) { totalCount pageInfo { hasNextPage }
      nodes { number title state stateReason repository { databaseId nameWithOwner } } } } } }
```

The aliases come from validated integers. The measured cost was 1 point for 100 issues with 50 links each; the spec says 3. Both are small.

**Interfaces**

```python
@dataclass(frozen=True)
class Blocker:
    repository: str; repository_id: int | None; number: int; title: str
    state: Literal["open", "closed"]; state_reason: str | None   # COMPLETED, NOT_PLANNED, DUPLICATE, REOPENED

@dataclass(frozen=True)
class IssueLinks:
    issue: IssueKey
    status: Literal["read", "unread"]
    complete: bool                             # every link is in `blockers`
    total: int | None
    blockers: tuple[Blocker, ...]
    read_at: datetime | None

# github_client.py: one batch of at most 100; the raw answer, or an exception from D1's _graphql
async def read_blocked_by(self, owner: str, repo: str, numbers: Sequence[int]) -> dict[int, dict | None]
# issue_links_service.py
def blocker_from(repository: str, repository_id: int | None, issue: dict) -> Blocker   # GraphQL or REST; "completed" and "COMPLETED" become the same
def total_blocked_by(issue: dict) -> int | None
async def read_links(client, owner, repo, totals: Mapping[int, int | None]) -> dict[int, IssueLinks]
```

- `total_blocked_by` reads `issue["issue_dependencies_summary"]["total_blocked_by"]`. Missing, not an int, a bool or negative → `None`.
- Total `0` → `read` and `complete`, no request. Total `None` → **query it**; it is "not read" only if the query fails too. Total above 0 → query.
- A batch that raises, or an answer without its repository, makes every issue of that batch `unread`. The other batches still run. A `null` issue is `unread`.
- **`complete` is its own fact, not a subtraction.** It is true only when `hasNextPage` is false, no node is `null` or malformed, the `(repository, number)` pairs are distinct, and their number equals both totals. Otherwise the evaluation says `blocker_unknown`, whatever the numbers are.
- `GithubRateLimited` → the rest is `unread`; it does not leave `read_links`.
- A failed batch is halved until the bad issue is alone, with at most 16 extra requests for each call. What is left then stays `unread`.

**Tests to write first**
- `test_missing_count_is_not_read_as_none`, `test_zero_makes_no_request`.
- `test_error_answer_makes_the_batch_unread`: through the real client and an HTTP transport.
- `test_one_bad_issue_is_isolated`: it is in the first half, and its 99 neighbours are read.
- `test_incomplete_connection_is_not_complete` (parametrized): fewer nodes; `hasNextPage` with matching totals; a `null` node; the same blocker twice; two totals that differ.
- `test_closed_blocker_is_kept_with_its_reason`, `test_rest_and_graphql_give_the_same_blocker`, `test_101_issues_use_two_requests`.

**Removal probes:** each part of `complete` (one case each).

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): read blocked-by links`

## D3: A complete reader for the ready list

**Depends on:** nothing. **It changes no dispatch.** D9 uses it behind the gate, D17 in production, U1a in the upgrade check.

**Facts:** `list_issues_with_label` (`github_client.py:208`) reads one page of 100. `_campaign_list` (`:340`) stops after ten pages of raw rows, and pull requests count in them. `get_issues_by_number` (`:232`) stores an answer under the number that was asked for, without looking at it, and one HTTP error ends the whole call. `get_issue` (`:469`) compares the address with regard to case. `poll_scope` asks GitHub while it holds the writer lock when two changes happened in the same second (`github_watcher_service.py:504-512`).

**Files**
- Modify: `app/services/github_client.py`; `app/services/github_watcher_service.py:476-512` (only the request under the lock)
- Create: `app/services/ready_list_service.py`
- Test: `tests/agent_teams/test_ready_list.py`; extend `test_github_client.py`, `test_github_watcher_service.py`

**Interfaces**

```python
@dataclass(frozen=True)
class ReadyList:
    listed: Mapping[int, dict]          # open, with the ready label: the only ones that admission may use
    confirmed: Mapping[int, dict]       # read one by one because they were absent from the list, in any state
    unreadable: frozenset[int]
    read_started_at: datetime
    def issue(self, number: int) -> dict | None: ...

async def read_ready_list(client, scope, *, absent: Callable[[set[int]], Awaitable[Collection[int]]]) -> ReadyList
```

- The list is read page by page to its end. **There is no limit on the number of issues.** Each next address is checked as in `_campaign_list`, and an address that comes twice ends the reading as failed. An issue that moved between two pages is kept once, with the newer `updated_at`. A failed page fails the reading; a part of the list is never used as the whole.
- `absent` returns the numbers that must be confirmed: the current rows in `pending`, `failed` and `escalated`, and the milestone waits, that are not listed. **Every pending row counts, also a marked, held or paused one.**
- Each confirmation is validated as in `github_coordination_service.py:303-318`: repository (without regard to case), number, state, labels with names, milestone, `updated_at`. A missing or wrong field makes this one issue `unreadable`. So does an HTTP error. The others are still read. An unreadable issue changes nothing: no withdrawal, no escalation, no start.
- `get_issue` compares the address without regard to case.
- The confirmation in `:504-512` moves before the lock. Under the lock, the deferral that was read before is compared again; when it changed, the issue is skipped in this poll. This is the only production change of the item.

**Tests to write first**
- `test_issue_101_is_listed`, `test_1200_labelled_pull_requests_do_not_hide_an_issue`, `test_repeated_page_address_fails`, `test_page_two_failure_fails_the_reading`.
- `test_issue_that_moves_between_pages_is_kept_once`.
- `test_every_absent_row_is_confirmed` (parametrized: marked, held, paused, failed, escalated, milestone wait).
- `test_malformed_confirmation_is_unreadable` (one case for each field), `test_one_failed_confirmation_keeps_the_others`.
- `test_repository_name_in_another_case_is_read`, also for `get_issue`.
- `test_no_request_under_the_writer_lock`, `test_changed_deferral_skips_the_issue`.
- `test_production_poll_still_uses_the_first_page`.

**Removal probes:** the field checks; the check of a repeated address.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dispatch): a complete reader for the ready list`

## D4a: Every merge path passes confirmed evidence

**Depends on:** nothing.

**Facts:** the automatic merge throws away the answer of `merge_pull` and never looks at its `merged` field (`github_verification_service.py:3605-3642`). The accepted delivery checks `merged is True`, but passes the pull request as it was **before** the merge and drops the `sha` (`github_accepted_delivery_service.py:183-192`). The recovery merge adds the `sha` to that old pull request (`github_recovery_merge_service.py:30-46`). `SAFE_SNAPSHOT_FIELDS` (`factory_audit_service.py:82`) would drop a merge commit. An open pull request also has a `merge_commit_sha`: a test merge.

**Files**
- Modify: `app/services/github_client.py:1359` (`merge_pull`), `github_verification_service.py:3604-3642,4548`, `github_accepted_delivery_service.py`, `github_recovery_merge_service.py`, `factory_audit_service.py:82,730-783`
- Test: extend `tests/agent_teams/test_github_verification_service.py`, `test_merged_item_settlement.py`, `test_recovery_merge.py`, `tests/factory/test_pull_request_facts.py`

**Behaviour**
- `merge_pull` raises `GithubClientResponseError` unless the answer has `merged is True`. The accepted delivery keeps its own code for `merged is False`. So an unconfirmed merge is never a delivery; the next poll reads the pull request.
- `_mark_merged_with_fact(db, item, pull, *, source, confirmed_merge_sha: str | None = None)` hands the value on to `record_merged_delivery`. The automatic, accepted and recovery paths pass the `sha` of the confirmed answer. A confirmed answer without a usable `sha` is still a merge; the commit is then unknown and D4b fills it.
- Without `confirmed_merge_sha`, the commit is taken from `pull` only when its number and base repository match, `merged is True` and `merged_at` is set.
- Snapshot field `merge_commit_sha`: 40 lower-case hex characters, anything else is left out. It is **not** in `_STABLE_EVIDENCE_FIELDS` (`:387`): a repeated record with a commit must match the first one without it.

**Tests to write first**
- `test_each_merge_path_records_its_commit`, over the real path of each caller of `_mark_merged_with_fact` (`github_verification_service.py:1181,1230,1659,2510,2672,3080,3307,3640`, `github_accepted_delivery_service.py:192`, `github_terminal_revision_service.py:665`) and of `record_merged_delivery` (`github_watcher_service.py:960`).
- `test_success_answer_without_merged_true_is_no_delivery` (missing, `false`, `null`).
- `test_test_merge_commit_is_not_recorded`: once with `merged` false **and** a `merged_at`, once with `merged` true and no `merged_at`.
- `test_replayed_delivery_with_a_commit_matches_the_first_record`, `test_squash_and_rebase_record_the_commit_on_the_branch`.

**Removal probes:** `merged is True` in `merge_pull`; `merged is True` and `merged_at` for a pull request (each has its own case above).

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/agent_teams -q`
- [ ] Commit `fix(merge): record only a confirmed merge, with its commit`

## D4b: Delivery records and unresolved pull requests

**Depends on:** D4a.

**Facts:** when an issue closes, the watcher can record `unknown` / `closed_unproven` and mark the item `completed` (`github_watcher_service.py:1198-1226`). The later reading of its pull request is limited per poll and needs the item to exist (`:855-866,921-946`). A pull-facts event from v4.6.1 has no commit and is returned unchanged for ever (`factory_audit_service.py:833-836`).

**Files**
- Create: `app/services/delivery_records.py`
- Test: `tests/agent_teams/test_delivery_records.py`

```python
@dataclass(frozen=True)
class DeliveryRecord:
    event_id: int; repository: str; issue_number: int; pr_number: int
    merge_commit_sha: str | None; merged_at: datetime | None; observed_at: datetime; superseded: bool

@dataclass(frozen=True)
class PullOutcome:
    state: Literal["merged", "closed_unmerged", "open", "unreadable"]; merge_commit_sha: str | None; merged_at: datetime | None

async def delivery_records(db, issues) -> dict[IssueKey, tuple[DeliveryRecord, ...]]      # the newest first
async def candidate_pulls(db, issues) -> dict[IssueKey, frozenset[int]]                   # factory pull requests without a known outcome
async def read_pull_outcome(client, repository, number, *, token) -> PullOutcome          # writes nothing
async def store_pull_outcome(db, repository, issue_number, number, outcome) -> None
```

- Records come from audit events only, across all teams: `delivery_evidence` with `delivered` and `github_pull_request_merged` (so a design accepted without a merge is not in it), and the `superseded` end events (decision 3). **No join to work items or scopes**, because they can be deleted. Select explicit columns: U1a runs this on an older schema.
- **Newest:** by `merged_at` where it is known, else by the time of the observation, then by event id. A late reading of an older merge does not replace a newer delivery.
- **Candidates:** every `pr_number` that an audit snapshot or a current row names for the issue, without a `delivered`, `closed_without_delivery` (with that pull request) or stored outcome. The snapshot names it already (`factory_audit_service.py:458-462`), so it survives the deletion of its team. The events are read once and kept as an index in memory, and each call adds the events after the last id.
- `store_pull_outcome` writes a new event `delivery_commit` with the operation id `delivery_commit:<owner/name>/pull/<n>` in lower case. It never changes the pull-facts event or its numbers, and a second write is a repeat. `delivery_records` joins it at every load. Only `merged` and `closed_unmerged` are stored.

**Tests to write first**
- `test_record_survives_the_deletion_of_its_team`, `test_v461_pull_facts_without_a_commit_are_completed`.
- `test_newest_delivery` (parametrized): both merge times; one unknown; an older merge that was observed later.
- `test_closed_unproven_item_leaves_a_candidate`: also after its team was deleted before the pull request was read.
- `test_closed_unmerged_pull_is_no_candidate`, `test_issue_without_a_factory_pull_has_none`.
- `test_outcome_is_stored_once`, `test_unreadable_and_open_are_not_stored`, `test_index_sees_an_event_added_later`.

**Removal probe:** the candidates of a deleted team.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/agent_teams -q`
- [ ] Commit `feat(audit): delivery records and unresolved pull requests`

## D4c: Repository identity across a rename

**Depends on:** nothing.

**Facts:** scopes, items and audit events carry only the repository's name. After a rename or a transfer, GitHub's links carry the new name. The factory's records are then not found, and rule 4 could release the work. GitHub gives each repository a number that never changes, and it redirects the old name.

**Files**
- Modify: `app/models/database.py`, `app/services/github_client.py`, `app/services/operations_health_service.py` (the finding `repository_renamed`)
- Create: `app/services/repository_identity.py`
- Test: `tests/agent_teams/test_repository_identity.py`

**Schema** `github_repository_names`: `name` (lower case, unique), `repository_id` nullable, `conflict` bool, `checked_at`.

- `resolve_repository(owner, repo) -> tuple[int, str] | None` in the client: `GET /repos/{owner}/{repo}`. It follows at most one redirect, and only to `https://api.github.com/repositories/<digits>`. It returns the number and the current name.
- `async def refresh_names(db, client, *, limit=5) -> None`: the names in scopes and in delivery events. Names without a number first; the names of current scopes again after an hour. **A name whose number changes gets `conflict`**, because another repository now has that name. A scope whose current name differs opens `repository_renamed` with both names.
- `async def aliases(db, repository, repository_id) -> Aliases` with `names` (all names with that number, and the name itself) and `unresolved` (names without a number or in conflict). D5b looks for rows and records under **all** aliases, and it compares repositories by number when both are known.
- **Only affected dependencies hold:** when a record under an unresolved name has the same issue number as a blocker, and nothing else proves that blocker, the result is `repository_unresolved`. A deleted repository keeps its name unresolved for ever, but it holds only a blocker with the same number. The way out is to remove or replace the link, as always.

**Tests to write first**
- `test_renamed_repository_is_one_repository`: an existing delivery, an unfinished item, and a team that was deleted before the rename.
- `test_unresolved_name_with_the_same_issue_number_is_reported`, `test_unresolved_name_without_that_number_is_ignored`.
- `test_reused_name_is_a_conflict`, `test_redirect_to_another_host_is_refused`, `test_rename_opens_a_finding`.

**Removal probes:** the conflict rule; the aliases in the lookup.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(github): know a repository by its number`

## D4d: A reopened issue is not closed again

**Depends on:** D1.

**Facts:** after an automatic merge a job closes the issue (`github_issue_closure_service.py`). When the reply is lost, the job runs again and closes every open issue it finds (`:50-54,93-139`), also one that a person has reopened.

**Files:** `app/services/github_issue_closure_service.py`, `app/services/github_client.py`; extend `tests/agent_teams/test_github_issue_closure.py`

- `last_reopened_at(owner, repo, number) -> datetime | None` through `_graphql`: `timelineItems(last: 1, itemTypes: [REOPENED_EVENT])`.
- `_issue_is_open` becomes `_closure_state -> "closed" | "open" | "reopened"`. For an open issue with the state reason `reopened` it reads that time. **Reopened after the merge → the job is complete and closes nothing.** Reopened before the merge → `open`: the delivery came later, so the job closes it as today. A failed reading → the job tries again later.
- It is used at all three places, also right before the comment and right before the close.

**Tests to write first:** `test_lost_reply_then_reopened_is_not_closed_again`; `test_reopened_between_the_comment_and_the_close`; `test_issue_reopened_before_its_merge_is_closed_once`; `test_unreadable_reopening_waits`; `test_retired_job_never_runs_again`.

**Removal probe:** the check right before the close.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `fix(closure): do not close a reopened issue again`

## D5a: The done rules and the evaluation

**Depends on:** D2.

**Files:** Create `app/services/dependency_rules.py` (pure). **Test:** `tests/agent_teams/test_dependency_rules.py`

```python
@dataclass(frozen=True)
class BaseTarget:
    repository: str; repository_id: int | None; branch: str; head_sha: str | None      # None: could not be read

@dataclass(frozen=True)
class BlockerFacts:                                         # for one blocker, already looked up under all aliases
    unfinished: bool                                        # rule 2
    delivery: Literal["none", "merged", "superseded"]       # rule 3, from the newest record (D5b fills it from D4b)
    merge_commit_sha: str | None                            # of that record; None: not known
    unresolved_pulls: frozenset[int]                        # factory pull requests without a known outcome
    contained: bool | None                                  # is the merge commit in target.head_sha; None: not known
    repository_unresolved: bool

@dataclass(frozen=True)
class BlockerResult:
    blocker: Blocker; from_mark: bool; done: bool; reason: HoldReason | None
    rule: Literal["2", "2a", "3", "4", "5"]
    required_sha: str | None                                # the merge that check 3 must find in the workspace

@dataclass(frozen=True)
class Evaluation:
    issue: IssueKey; target: BaseTarget; started: bool
    links: IssueLinks; mark_event_id: int | None
    results: tuple[BlockerResult, ...]                      # done and undone
    observed_at: datetime                                   # when the reading of the links and labels began
    @property
    def hold(self) -> Hold | None: ...                      # Hold(reason, blockers: tuple[BlockerResult, ...])
    @property
    def warning(self) -> Hold | None: ...                   # undone links of a started item
    @property
    def required_shas(self) -> tuple[str, ...]: ...
    def same_decision(self, other: "Evaluation") -> bool: ...   # target, mark, and every result

def evaluate(issue, target, links, mark: Blocker | None, facts, *, started, observed_at) -> Evaluation
def to_json(evaluation) -> dict; def from_json(value: dict) -> Evaluation
```

`BlockerFacts` has plain values, so this item does not wait for D4b.

**The rules, in this order**

| Rule | Condition | Result |
|---|---|---|
| 2a | open, with GitHub's state reason `REOPENED`, and a delivery exists | not done, `blocker_reopened` |
| 2 | a current work item of any team in this factory (`milestone_replaced_at IS NULL`), status not in `FINISHED_STATUSES` | not done, `blocked` |
| 5 | closed `NOT_PLANNED` or `DUPLICATE` | not done, `blocker_cancelled`, **also when it was delivered** |
| 3 | a delivery with a pull request; a `superseded` one counts only when the issue is closed `COMPLETED` | same repository: done when the merge commit is in `target.head_sha`; not in it → `merge_not_in_base`; not known → `merge_unproven`. Other repository: done |
| 3 | no delivery that counts, but a factory pull request without a known outcome | not done, `merge_unproven` |
| — | records exist under an unresolved name | not done, `repository_unresolved` |
| 4 | closed `COMPLETED` | done |
| 5 | anything else, also closed without a reason | not done, `blocked` |

- The rule for an unresolved name also stands before "other repository: done" when the repository of the waiting item itself is unresolved.
- `links.status == "unread"` → `links_unread`. `complete` false → `blocker_unknown`. The mark is a blocker like any other, with `from_mark`.
- **What holds:** an unstarted item is held by every undone result and by unread or incomplete links. A started item is held only by its mark (D12). `required_shas` follows the same choice.
- The issue's state comes from GitHub, the rest from the factory's own records.

**Tests to write first**
- One test for each table row, and `test_rule_order` (parametrized) for every pair that can meet.
- `test_reopened_with_its_merge_in_the_branch_holds`, `test_issue_left_open_after_its_merge_is_done`, `test_reopened_then_closed_as_completed_is_done_again`, `test_delivered_then_closed_as_duplicate_holds`, `test_reopened_and_unfinished_says_reopened`.
- `test_merged_into_another_branch_and_closed_as_completed_holds`, `test_unresolved_factory_pull_holds_a_closed_issue`, `test_closed_issue_without_a_factory_pull_is_done`.
- `test_superseded_original_that_is_open_is_not_done`, `test_superseded_and_closed_needs_its_merge_in_the_branch`.
- `test_started_item_is_held_by_its_mark_only`, `test_evaluation_survives_json`, `test_same_decision_sees_each_change`.

**Removal probes:** each row before rule 4; 2a before 3; "cancelled" before 3; the condition for `superseded`.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): decide when a blocker is done`

## D5b: Facts and merge proofs

**Depends on:** D4b, D4c, D5a.

**Files**
- Create: `app/services/dependency_facts.py`
- Modify: `app/services/github_client.py:723` — `is_commit_ancestor` accepts `token: str | None`, as `_headers` does already
- Test: `tests/agent_teams/test_dependency_facts.py`

```python
async def read_target(client, scope, *, base_ref=None) -> BaseTarget
async def load_facts(db, blockers, target) -> dict[IssueKey, BlockerFacts]                       # local only; safe under the writer lock
async def prove(db, client, scope, blockers, target, *, store: bool = True) -> ProofRound        # requests; never in a transaction
```

- `read_target`: `normalize_base_ref` (`github_verification_service.py:785`), then `get_ref` (`github_client.py:643`), once per scope and poll. A failure gives `head_sha = None`.
- `prove` works only for blockers that reach rule 3. It reads the outcome of a factory pull request that is not resolved, or whose commit is not known (D4b), and then compares commits. The token is `github_approval_service.github_read_token(scope)` (`:442`); `None` means the client's own token.
- **A comparison is kept only for the exact pair of commits**, never for a branch name, and is final. The comparisons are in memory: at most 10,000, keyed `(repository number or name, merge sha, head sha)`, the oldest dropped first. `load_facts` puts them into `contained`. After a restart the polls prove them again.
- **At most 50 requests per scope and round, in turn.** A cursor per scope starts the next round after the last blocker of this one, like `FactoryResultCursor` (`github_watcher_service.py:893-906`), also when the head has moved. What was not asked is `merge_unproven` in this round.
- With `store=False` nothing is written; the outcomes are in the returned `ProofRound`, and `load_facts` accepts it as an extra source. U1a uses it.
- The loaders select explicit columns that exist in v4.6.1, and treat a missing table of v4.7 as empty.

**Tests to write first**
- `test_blocker_on_another_team`, `test_delivery_of_a_deleted_team`, `test_deferred_item_is_not_done`, `test_replaced_item_is_not_unfinished`, `test_retried_item_is_not_done`, `test_other_repository_is_done_by_its_merge`.
- `test_merge_reaches_the_branch_later`, `test_branch_moved_back_is_asked_again`, `test_proof_is_seen_by_a_later_load`, `test_restart_proves_again`.
- `test_moving_head_and_120_blockers_are_all_proven_in_turn`: the head changes in every round.
- `test_unreadable_pull_request_is_unproven`, `test_store_false_writes_nothing`, `test_loads_on_a_v461_schema`, `test_renamed_repository_is_found`.

**Removal probes:** the head SHA in the key; the cursor.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): load facts and prove merges`

## D6a: Store the links of the whole campaign

**Depends on:** C2b, D2.

The chain, the cycles and the reasons of unlabelled issues need the links of all campaign issues, open and closed.

**Files:** `app/services/campaign_reading_job.py`, `issue_links_service.py`, `app/models/database.py`, `app/services/github_offline.py:65-117` (seeded labels and links for the test instance); `tests/agent_teams/test_stored_links.py`

**Schema** `github_issue_links`: `repository`, `issue_number` (unique together), `status`, `complete`, `total`, `blockers` JSON, `read_at`, `attempted_at`. `store_links(db, repository, links, *, started_at)` writes only when `started_at` is newer. A failed reading changes `status` and `attempted_at` and keeps the old blockers for display. `load_links(db, repository, numbers)`. **No start reads this table.**

- After a complete reading (C2a) the job reads the links of the issues whose stored total is not 0. Total 0 is stored without a request.
- The job also takes the issues that have an unfinished work item in the scope, so that a team without a campaign gets reasons too.
- Read again when the total or the state changed, or after ten minutes. A change of a blocker's state does not change the waiting issue, hence the ten minutes.
- When less than a tenth of the GraphQL quota is left, the job waits. The poll does not. A failed link reading never makes the campaign reading fail.

**Tests to write first:** `test_unlabelled_and_closed_issues_get_links`, `test_link_failure_keeps_the_count`, `test_unchanged_issues_are_not_read_each_minute`, `test_low_graphql_quota_is_left_to_the_poll`, `test_older_reading_does_not_replace_a_newer_one`, `test_disabled_scope_is_read`, `test_test_instance_reads_seeded_links`.

**Removal probes:** the quota rule; the newer-only write.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): store the links of the campaign`

## D6b: Display decisions for every campaign issue

**Depends on:** D5b, D6a.

An issue without a work item has no hold, and a disabled team has no poll. Pages still need a reason for them, and the merge proofs are kept in memory only.

**Files:** create `app/services/dependency_display_service.py`; modify `app/services/campaign_reading_job.py`, `app/models/database.py`; `tests/agent_teams/test_dependency_display.py`

**Schema** `dependency_display_decisions`: `scope_id` (FK, CASCADE), `issue_number` (unique together), `evaluation` JSON, `observed_at`.

- After D6a's step the job makes an `Evaluation` for each of those issues, with D5a's rules, the scope's own target and D5b's `prove`. It stores the evaluation and replaces only an older one. It runs for each scope that the job reads, also when the team or the repository is off.
- `load_display(db, scope_ids) -> dict[tuple[int, int], Evaluation]`, keyed by scope and issue number.
- **Never for a start.** A test scans the imports: `github_dispatch_service.py`, `dependency_gate.py` and `dependency_hold_service.py` do not import this module or `load_links`.
- For a pending item the pages prefer the stored hold of the poll (D9). The display decision serves everything else, also the warning "Started before #123 was linked".

**Tests to write first:** `test_unlabelled_issue_behind_a_merge_in_another_branch_has_a_reason`, `test_disabled_scope_recovers_its_decisions_after_a_restart`, `test_two_teams_with_two_branches_get_two_decisions`, `test_dispatch_never_imports_display`, `test_older_decision_never_replaces_a_newer_one`.

**Removal probe:** the newer-only write.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): reasons for issues without a work item`

## D7a: "Started" means that the assignment Mail is stored

**Depends on:** nothing.

**Facts:** the launch carries the brief too (`slot_prompt_overrides`, `github_dispatch_service.py:1675`), and it runs also when the Mail failed (`:2326`). A reused pane reports success without having received that text (`agent_team_service.py:1185-1240`). A new session whose pane binding fails is reported as a failed launch without its tmux target (`:1346-1369`), so the caller releases the workspace while the builder may be running (`github_dispatch_service.py:1711-1721`). So the result of a launch says nothing reliable about the brief.

**Files**
- Modify: `app/models/database.py` (`GithubWorkItem`): `first_brief_at: datetime | None`, `unstarted_attempt: int | None`; `app/database.py`
- Modify: `app/services/github_dispatch_service.py:965-998,1640-1755,2287-2330`; `app/services/agent_team_service.py:1284-1369`
- Test: `tests/agent_teams/test_dispatch_started.py`

**Behaviour**
- **The committed assignment Mail is the first brief.** `store_assignment(db, item, …)` does in one transaction: `send_message(..., commit=False, delivery_key=f"dispatch-brief:{item.id}:{item.dispatch_nonce}")`, `brief_message_id`, and `first_brief_at` when it is empty. After the commit it wakes the agent with `auto_nudge_members`. The member row is made before the transaction.
- **The launch runs only after that commit.** Without a stored Mail nothing is launched, and the reservation is given back (until D7c through the existing release; the item is pending with `pending_reason = "brief_not_stored"`). This ends the launch with a brief that exists only as start text. The text still goes along when a session is started.
- An error during or after the commit needs no guess: the row is read again. Both facts are in it, or neither. A failed wake after the commit changes nothing; the existing reminder repeats it.
- `prepare_attempt` sets `unstarted_attempt` to the new `dispatch_attempt` in the same statement. It means: "v4.7 made this attempt, so an empty `first_brief_at` is a fact." D7b needs it.
- `first_brief_at` is never cleared: not by a retry, a handoff or a resume. A new work item after a milestone return starts empty.
- `_execute_plan_item`: when `spawn_session` returned and something after it failed, the failed result keeps the session name, tmux target and process id. The caller then keeps the lease, as it does today for a failed launch with a target, and nobody else gets the workspace.
- A failed or unknown launch after the Mail is a started item: `failed` or `launch_outcome_unknown` as today, never sent again by itself, and visible for recovery.

**Tests to write first**
- `test_mail_and_moment_are_one_commit`: stop before and after it; a new session sees both or none.
- `test_failed_mail_launches_nothing_and_frees_the_reservation`: with a reusable pane, and with a database error and an ordinary one.
- `test_failed_wake_after_the_commit_still_launches`, `test_same_attempt_never_gets_two_mails`.
- `test_stop_between_mail_and_launch_is_started`, `test_unknown_launch_is_started_and_not_sent_again`.
- `test_binding_failure_after_the_spawn_keeps_the_lease`.
- `test_retry_keeps_started`, `test_new_item_after_a_milestone_return_is_not_started`.

**Removal probes:** "no Mail, no launch"; the kept tmux target.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `fix(dispatch): store the brief before the launch`

## D7b: Decide what existing items had started

**Depends on:** D7a.

**Facts:** a stopped item may never have had a brief. An item that was launched with a failed Mail and then retried has no Mail id, no acknowledgement and no pull request, because a retry clears them (`:896-921`). A retry keeps `launch_id`, `dispatch_attempt` and `brief_message_id`. The Mail row itself is never removed; its payload names the work item.

**Files:** create `app/services/start_evidence.py`; modify `app/database.py`; `tests/agent_teams/test_start_evidence.py`, `tests/upgrade/`

`classify_start(row, evidence) -> "started" | "not_started" | "uncertain"`, over explicit v4.6.1 columns, in this order:

1. **Started:** an assignment Mail for this item (kind `github_dispatch_assignment`, not older than the item), `brief_message_id`, an acknowledgement, a pull request now or in a delivery event, or a launch entry of its `launch_id` with the action `spawn` and a status that is not failed or blocked.
2. **Not started:** `unstarted_attempt == dispatch_attempt`: v4.7 knows it. Or `dispatch_attempt` is 0 and there is no launch: no attempt was ever prepared. Or its launch entry says `reuse`, `adopt`, `blocked` or `skip`: nothing was delivered without a Mail.
3. **Uncertain:** everything else, for example a prepared attempt without a launch result, or a failed spawn.

- **Uncertain counts as started.** It is never withdrawn and never sent again by itself. A `pending` one that still has its attempt (`dispatch_nonce`) becomes `escalated` with `launch_outcome_unknown` and its lease is kept, with the note "The factory cannot tell whether a builder received this work. Check the builder, then retry or end the item." A person decides. A pending one without an attempt was retried by a person already and goes on.
- It runs at every start, for rows with an empty `first_brief_at`. It is safe to repeat, because rule 2 protects what v4.7 knows. So it also finds what v4.6.1 did between a downgrade and a second upgrade.
- U1a calls the same function on the old database.

**Tests to write first** (rows made by v4.6.1 code, one for each)
- `test_stopped_before_the_brief_is_not_started`, `test_never_prepared_is_not_started`: a link holds both after a retry.
- `test_failed_mail_with_a_started_session_then_retry_is_started`, `test_reused_pane_without_mail_is_not_started`.
- `test_prepared_without_a_result_is_escalated_and_keeps_its_lease`, `test_failed_spawn_is_uncertain`.
- `test_second_start_changes_nothing`, `test_unstarted_item_of_v47_stays_unstarted`.
- `test_retry_made_during_a_downgrade_is_found`.

**Removal probes:** rule 2's first part; the check of the Mail row.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/upgrade -q`
- [ ] Commit `feat(dispatch): find out which items had started`

## D7c: Release an unstarted reservation in one transaction

**Depends on:** D7a.

**Facts:** `_release_acquisition` reads the owner from the item (`github_workspace_service.py:776-780,806`). Without an owner, `revoke_push_token` returns without revoking (`:345-352`). So the item must not lose its owner first. `end_stopped_item` shows the safe way: `force_release_acquisition` with a `before_commit` that changes the item inside the same transaction (`github_end_stopped_item_service.py:133-222`).

**Files:** create `app/services/unstarted_release.py`; modify `app/services/github_dispatch_service.py`; `tests/agent_teams/test_unstarted_release.py`

```python
@dataclass(frozen=True)
class Reservation:                      # taken when the caller read the item
    item_id: int; identity: tuple; owner_slot_id: int | None; mark_event_id: int | None
    acquisition: tuple | None           # workspace id, leased_at, lease_token

async def release_unstarted(db, scope, reservation, *, then: Mapping[str, Any], audit: Callable | None = None) -> bool
```

- `then` holds the final values: pending with a hold or a reason, or withdrawn (D8). The function adds the cleared `_ATTEMPT_MARKERS`, `owner_slot_id`, `routing_method`, `dispatched_at`, `workspace_wait_reason` and `approval_round_count = 0`.
- It accepts an item in `pending`, or in `dispatched` when the caller made that claim itself. The conditional update needs the exact identity, the same mark and `first_brief_at IS NULL`. **A stopped item, a started item or a claim of someone else is never touched.**
- With a lease: `force_release_acquisition` with the exact lease and a `before_commit` that makes the item update and the audit event once, although it is called up to three times. The owner was read before, so the credential is revoked. Without a lease: the same update and one commit.
- **A refused release changes nothing.** The item keeps its owner and its lease, and nobody else can take either. When the credential cannot be revoked or the configuration cannot be restored, the item gets `pending_reason = "workspace_not_released"` and the note of the exception, and the next poll tries again. The existing lease reminder shows it.
- D7a's failed Mail uses it from here on.

**Tests to write first**
- `test_push_credential_is_revoked`: with a real recorded token subject.
- `test_release_frees_the_builder_and_the_workspace`: another item takes both.
- `test_changed_lease_changes_nothing`, `test_changed_item_changes_nothing`, `test_started_stopped_and_foreign_claims_are_refused`.
- `test_stop_at_each_step_leaves_both_or_neither`, `test_failed_revocation_keeps_the_item_reserved_and_is_retried`.

**Removal probes:** `first_brief_at IS NULL`; the lease in the comparison; the owner read before the update.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dispatch): give an unstarted reservation back safely`

## D8: Withdraw an unstarted item quietly

**Depends on:** D3, D7c. **It is called only through the gate** (D9, D17).

**Facts:** a missing label on a pending item escalates it as `dispatch_label_removed` (`dispatch_pending`, `:1447-1471`). A `cancelled` row stops a new admission unless a milestone deferral exists (`_upsert_item`, `github_watcher_service.py:595-602`). `_scope_identity_in_use` (`app/api/v1/agent_teams.py:823`) refuses a repository change while a row is `pending`.

**Files:** create `app/services/github_withdrawal_service.py`; `tests/agent_teams/test_quiet_withdrawal.py`

- `async def withdraw_unstarted(db, scope, reservation, *, issue, observed_at, reason: Literal["label_removed", "issue_closed"]) -> bool` calls `release_unstarted` with `dispatch_status = "cancelled"`, `pending_reason = NULL`, `milestone_replaced_at = now` and the audit event `work_item_withdrawn`. One transaction; no step through a free `pending` item.
- `async def withdraw_absent(db, scope, ready) -> None`, for every current pending unstarted row whose **confirmed** issue (D3) has no label or is closed, **whatever its hold, mark or pause state**. `dispatch_pending` is the wrong place: it returns early for a paused team (`:1370-1376`) and never sees a marked or held item (`:1391-1397`).
- **Why `milestone_replaced_at`:** the unique index, admission, marks and counts all read "current row" as `milestone_replaced_at IS NULL`. The row becomes history, and the next poll with the label creates a new item. No new status is needed.
- The event kind is new, because `stopped_work_item_ended` counts as a departure from the campaign (`campaign_record_service.departures`, `:389`).
- No Mail, no attention entry, no operations finding.
- An open issue that has another milestone is not withdrawn here. `_reconcile_closed_issues` (`github_watcher_service.py:748`) defers it in the same poll. That path refuses an unstarted item with a lease (`github_end_stopped_item_service.py:142`), so its reservation is released first.
- A **started** item without its label keeps today's escalation.

**Tests to write first**
- `test_label_removed_withdraws_without_an_alarm`, `test_label_added_again_makes_a_new_item`, `test_closed_issue_is_withdrawn`.
- `test_withdrawal_whatever_the_state` (parametrized: held, marked, paused, prepared with a lease).
- `test_repository_and_branch_can_change_after_withdrawal`: `PATCH` of the scope answers 200.
- `test_started_item_still_escalates`, `test_unreadable_issue_withdraws_nothing`, `test_prepared_issue_that_left_the_milestone_is_deferred`.
- `test_withdrawal_and_claim_race`: one of them wins, never both.
- `test_retrospective_ignores_withdrawn_rows`.

**Removal probes:** the started check; the rule for unreadable issues.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(dispatch): withdraw unstarted work quietly`

## D9: Evaluate and hold waiting items (gate off)

**Depends on:** D3, D5b, D7c.

**Files**
- Modify: `app/models/database.py`, `app/database.py`: `dependency_hold` JSON (`none_as_null=True`), `dependency_checked_at`
- Create: `app/services/dependency_gate.py`, `app/services/dependency_hold_service.py`
- Modify: `github_dispatch_scheduler.py`, `github_watcher_service.py`, `github_dispatch_service.py` (the parameter `dependencies`), `github_work_item_disposition_service.py`
- Modify: `tests/conftest.py` — one fixture with a gate, deterministic lists and links, and a client that fails on any other request
- Test: `tests/agent_teams/test_dependency_hold.py`

**With a gate, a poll does this, in this order**
1. `read_ready_list` (D3) and `read_links` for the listed issues, before the writer lock (`:476`).
2. Admission from `ready.listed`, and its commit, unchanged. Then `withdraw_absent` (D8, from D17 on).
3. `evaluate_scope(db, scope, client, ready, links)` for every current pending item: `read_target`, `load_facts`, `prove`, `load_facts` **again**, `evaluate`, store.
4. A newly held item with a prepared reservation is released with D7c, with the hold in `then`.
5. `dispatch_pending(..., ready=ready)`. The difficulty is compared with `ready.read_started_at`, not with the end of the poll (`:1407`).

**The stored decision:** `dependency_hold` is `to_json(evaluation)` with `source` (`poll`, `start`, `assignment`, `workspace`), only when the item is held. `dependency_checked_at` is `evaluation.observed_at`, **also for a free result**.

**A late poll changes nothing.** Every write of a hold needs: the exact item identity (`_item_identity_clause`), the same `retry_requested_at`, the same mark event, the scope's repository and base branch as they were read, and `dependency_checked_at IS NULL OR dependency_checked_at < :observed_at`. Only `pending` rows are written. A stopped item or a claim is never touched and never becomes `pending`.

**Selection:** `dependency_dispatch_allowed()` is `milestone_replaced_at IS NULL`, and no hold or a started item. For the dispatcher also `dependency_checked_at >= ready.read_started_at`: an item that this poll did not evaluate does not start. `pending_dispatch_allowed()` stays as it is until D17.

- An exception in the evaluation of one item: with a confirmed total of 0 and no mark it is free; every other item gets `links_unread`. It does not stop the poll. `GithubRateLimited` on REST still ends the poll as today.
- A paused team is evaluated too. Recovery-only mode does not dispatch, so it is not evaluated.
- The text of the hold also goes into `status_note`. A blocker in another repository is "Waiting for an issue in another repository" there, because every reader gets this field. When the hold ends, the note is cleared if it still has that text.

**Tests to write first**
- `test_without_a_gate_nothing_changes`: the requests, the order and the result of one poll are those of v4.6.1, also with 101 ready issues and an open blocker. The existing tests of the scheduler, watcher and dispatcher pass unchanged.
- `test_open_blocker_holds`, `test_link_removed_releases_in_the_next_poll`, `test_link_added_holds_in_the_next_poll`, `test_every_team_is_held`.
- `test_links_failure_starts_items_without_links`.
- `test_merge_during_the_evaluation_uses_the_second_read`.
- `test_slow_poll_never_replaces_a_newer_decision`: held then free, and free then held.
- `test_changed_item_mark_or_base_is_not_written` (parametrized), `test_preserved_stopped_attempt_stays_stopped`, `test_older_labels_do_not_replace_a_confirmed_difficulty`.
- `test_item_that_was_not_evaluated_does_not_start`, `test_held_prepared_item_is_released`.
- `test_status_note_hides_a_blocker_in_another_repository`.

**Removal probes:** the second fact load; `dependency_checked_at` in the write; the mark in the write; `dependency_checked_at` in the selection.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/factory -q`
- [ ] Commit `feat(dependencies): evaluate waiting items behind a gate`

## D10a: Read the issue again before the start (gate off)

**Depends on:** D8, D9.

**Files**
- Modify: `app/services/dependency_gate.py`; `app/services/github_dispatch_service.py` — just before `_claim_dispatch_start` (`:1536`)
- Test: `tests/agent_teams/test_dependency_start_check.py`

```python
@dataclass(frozen=True)
class StartCheck:
    outcome: Literal["start", "held", "withdraw", "rerouted", "unreadable"]
    evaluation: Evaluation | None
    issue: Mapping | None                      # this second reading; the brief uses it
    route: RouteFacts | None                   # labels, issue type, difficulty, lane, milestone, matching team, owner
```

- It reads the issue with `get_issue`, and the links only when the total is not 0. So an item without links needs no GraphQL. A marked item reads its marked issue again. It uses the target of this poll and D5b's facts.
- **Ask only when the item can start now.** `slot_is_busy` and `scope_active_count` are checked first without a request, both without the item itself (`exclude_item_id`), because a prepared item occupies its own builder.
- **The route follows the admission rules.** `matches_milestone_route` with freshly loaded `milestone_routes` (`github_watcher_service.py:201-209`), also for a team without a milestone, which is only the fallback. Ready label, design label and issue type, difficulty and lane are checked against the chosen builder.
- `held` → store the hold with `source = "start"`. `withdraw` → D8. `rerouted` → the assignment is no longer the one that was chosen: another team, issue type or lane. The next poll admits, defers or routes it again, without the frozen builder. `unreadable` → `pending_reason = "issue_unreadable"`. A REST limit ends the round.
- **Every outcome but `start` releases the unstarted reservation first (D7c)**, in the same transaction as its result. Then the next item is tried. A milestone exit is deferred after that release.
- A started item is not held by a link. Its label, milestone and mark are checked.
- The evaluation, the issue and the route go on to the claim, the workspace (D11) and the assignment (D10b) as one object. Nothing is looked up again under another name.

**Tests to write first**
- `test_link_added_after_the_poll_holds`, `test_label_removed_after_the_poll_withdraws`, `test_issue_closed_after_the_poll_withdraws`.
- `test_issue_moved_to_another_team_does_not_start`: with a team that has a milestone, and with the fallback team. `test_design_label_after_the_choice_is_rerouted`, `test_harder_issue_than_the_builder_allows_is_rerouted`.
- `test_unreadable_issue_does_not_start_and_does_not_stop_the_next_one`, `test_graphql_limited_item_without_links_starts`.
- `test_busy_builder_costs_no_request`, `test_ten_waiting_items_and_one_free_builder_cost_one_read`, `test_prepared_item_does_not_block_itself`.
- `test_every_refusal_frees_builder_and_workspace` (parametrized over the four outcomes): a second item takes both in the same poll.

**Removal probes:** the links read; the route of the fallback team; the release before the next item.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dependencies): read the issue again before the start`

## D10b: Check the decision when the brief is stored (gate off)

**Depends on:** D10a.

**Facts:** the claim commits before the workspace, the authentication, the preparation and the Mail (`github_dispatch_service.py:1536-1666`). `_start_remains_current` (`:1155-1209`) checks the item, the builder, the authority and the lease, and commits **before** the Mail. It does not know the pause, the milestone or the blockers.

**Files:** `app/services/dependency_gate.py`, `app/services/github_dispatch_service.py:1155-1209,1536-1666`; `tests/agent_teams/test_dependency_assignment.py`

- With a gate, `store_assignment` (D7a) does all of this in **one transaction**, after everything that needs GitHub or git:
  1. Take the writer lock, as `_start_remains_current` does.
  2. Its conditions: item identity, builder, authority, difficulty, exact lease. Now also: the team is not paused, no operator hold, the scope's repository and base branch are unchanged, and the milestone route still names this team.
  3. `load_facts` again, `evaluate` with the links of the second check, and `same_decision` with the result that came with the claim. A new unfinished item, a newer delivery, a changed mark or a missing proof is a change.
  4. The Mail, `brief_message_id`, `first_brief_at`, commit.
- No request is made under the lock.
- **Refused:** no Mail and no launch. The reservation is released (D7c), with the new hold and `source = "assignment"` when there is one. The next poll decides again.
- The claim keeps its own checks and takes the evaluation only to pass it on.
- **What is left** is what the spec accepts: a link or label that changes on GitHub after the second check. It counts as added after the start.

**Tests to write first** (each change happens after the claim and before the Mail)
- `test_another_team_starts_the_blocker`, `test_newer_delivery_to_another_branch`, `test_mark_is_set_or_changed`.
- `test_team_is_paused`, `test_base_branch_setting_changes`, `test_milestone_route_changes`, `test_lease_changes`.
- `test_refusal_sends_no_mail_and_starts_no_session`: the launcher is never called, and builder and workspace are free.
- `test_two_controllers_store_one_brief`, `test_no_request_under_the_lock`.

**Removal probes:** the second `load_facts`; each new condition of step 2.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dependencies): decide in the transaction that sends the brief`

## D11: Check the prepared workspace (gate off)

**Depends on:** D10a.

**Facts:** a workspace that the item already holds is returned without a reset (`github_workspace_service.acquire`, `:205-220`). A new one is fetched and reset to `scope.base_ref`; `origin/HEAD` is resolved afterwards from a local reference (`resolve_attempt_base_ref`, `:585`). So the branch that the poll asked about and the code on disk can differ.

**Files**
- Modify: `app/services/github_workspace_service.py` — beside `resolve_attempt_base_ref`
- Modify: `app/services/github_dispatch_service.py` — between `resolve_attempt_base_ref` (`:1577-1582`) and `prepare_attempt` (`:1608`), and for a prepared attempt
- Modify: `app/services/dependency_gate.py`, `app/services/operations_health_service.py` — the finding `dependency_base_mismatch`
- Test: `tests/agent_teams/test_dependency_workspace_check.py` with real temporary git repositories

**Interface:** `async def missing_merges(self, workspace, shas: Collection[str]) -> list[str]`. For each SHA: `git -C <path> merge-base --is-ancestor <sha> HEAD`. **Only exit 0 means contained.** The SHA was validated as 40 hex characters.

**Behaviour**
- It checks `evaluation.required_shas`, for a new and for a kept workspace. For a started item with a mark these are the merges of the mark. No GitHub request.
- **The branch name is compared too:** the prepared base (`dispatch_base_ref` or the resolved one, without `origin/`) must equal `evaluation.target.branch`. Two names can point to one commit today and differ tomorrow.
- Missing → D7c with the hold `merge_not_in_base` and `source = "workspace"`. A started item with a mark keeps its lease rules of today and is held by its mark.
- **The next poll tries again with a fresh workspace.** It evaluates the item as always, so a removed link or a new head takes effect at once.
- When the same requirement (the same missing SHAs and the same target) fails three times in a row, `dependency_base_mismatch` opens, and this item is tried again when the requirement changes or after ten minutes. The count is in memory, like the missed admissions (`operations_health_service.py:445`). A passed check or a changed requirement clears it.

**Tests to write first** (real git)
- `test_merge_squash_and_rebase_are_contained`.
- `test_branch_moved_back_after_the_choice_does_not_start`, `test_replaced_branch_with_the_same_name_does_not_start`.
- `test_renamed_default_branch_does_not_start`: both names point to the same commit.
- `test_kept_older_workspace_is_released`, then the next poll starts in a fresh one.
- `test_any_other_exit_is_missing` (1, 124, 128).
- `test_no_brief_and_no_launch_on_failure`, `test_no_github_request`.
- `test_third_failure_waits_and_opens_one_finding`, `test_removed_link_ends_the_wait_at_once`.

**Removal probes:** the check itself; "only exit 0"; the comparison of the branch names.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams -q`
- [ ] Commit `feat(dependencies): prove the merges in the prepared workspace`

## D12: The existing "waiting" and "split" marks (gate off)

**Depends on:** D10b, D11.

**Facts:** the claim clears the mark at once (`github_dispatch_service.py:1269`), and the item can go back to `pending` when no workspace is free (`:1544-1562`). Then the mark is gone. Today's SQL rule accepts any merged or completed item of that number, whatever its branch (`github_work_item_disposition_service.py:77-95`). A `409` of this route carries only a code (`github_coordination.py:66`).

**Files**
- Modify: `app/services/dependency_gate.py`, `dependency_hold_service.py`, `github_dispatch_service.py`, `github_work_item_disposition_service.py`; `app/api/v1/github_coordination.py:43-67`; `app/api/v1/route_authority.py:411`; `app/models/schemas.py:3492-3540`; `app/services/supervisor_caller.py` (`SUPERVISOR_WRITES`)
- Test: extend `tests/agent_teams/test_work_item_dispositions.py`, `tests/users/test_supervisor_writes_and_mail.py`

**Behind the gate**
- A mark on a pending item is a blocker in the evaluation (`from_mark`), in the same repository. The poll and the second check read its issue with REST, at most once per number and round. When that reading fails, the item is held with `links_unread`, also when its links total 0.
- **It holds whether or not the item has started,** until its issue is done by the rules or the mark is cleared. The selection becomes: no hold, or started and the hold has no `from_mark` result. `milestone_replaced_at IS NULL` stays.
- **The mark stays until the brief of that attempt is stored** (`store_assignment` clears it), or until someone clears it. A failed workspace, authentication or preparation keeps it.
- The poll also evaluates stopped items with a `waiting` mark. It stores the evaluation in `dependency_hold`, held or not, with the same write rules. It changes nothing else of a stopped item. D14b shows the result.
- A new `waiting` mark on a pending item is refused: `409` with `detail = {"code": "use_blocked_by_link", "message": …}` for an unstarted one: "This item has not started. Open issue #N on GitHub and add 'blocked by #M'. The factory holds it until #M is delivered." A started one gets `disposition_invalid_work_item_state`. **Until D17 the old behaviour stays**, because links do not hold anything yet.

**Now, without the gate**
- **Clear:** `DELETE /agent-teams/github-scopes/{scope_id}/work-items/{work_item_id}/disposition`, body `{"reason"}`, same authority as the `PUT`, audited as `work_item_disposition` with `after_values.kind = null`. For `waiting` on pending and stopped items, and for `split`. No mark: `200` with `cleared: false`.
- `split` never releases anything. `load_display_states` keeps counting merged parts for the Leader's "ready to end".
- The Mail shim has no tool for the `PUT` today, so this item adds none for the `DELETE`. Both accept the Leader's Mail session.

**Tests to write first**
- `test_new_mark_on_unstarted_item_explains_the_link`: the answer has the text. `test_stopped_item_can_still_wait`, `test_without_a_gate_a_new_mark_is_still_accepted`.
- `test_old_mark_follows_the_done_rules`: merged into another branch → still held.
- `test_migrated_started_mark_is_not_selected` and `test_migrated_started_mark_is_refused_at_the_assignment`: two tests, so that one guard does not hide the other.
- `test_mark_survives_a_missing_workspace_and_a_failed_preparation`, and then its issue is reopened: the next attempt does not start.
- `test_branch_moved_back_with_an_older_prepared_workspace_and_a_mark`.
- `test_marked_issue_is_read_again_before_the_start`, `test_marked_item_does_not_start_when_the_reading_fails`.
- `test_cleared_mark_lets_the_item_start`, `test_clear_is_audited`, `test_clear_authority` (Leader, Director, Supervisor on an acting team; refused for a member and another team), `test_split_mark_releases_nothing`.

**Removal probes:** `from_mark` in the selection; the mark in the assignment; the kept mark after a failed preparation; the refusal; the authority entry.

- [ ] Write the tests, see them fail, implement, run `tests/agent_teams tests/users -q`
- [ ] Commit `feat(dependencies): marks follow the same rules as links`

## D17: Switch dispatch over

**Depends on:** D4d, D7b, D12 (and so all of D3 to D12). **From this merge on, links hold work.**

**Files**
- Modify: `github_dispatch_scheduler.py:160-195,429-451`, `github_watcher_service.py:450-570,710-748`, `github_dispatch_service.py`, `github_work_item_disposition_service.py:77-95`, `factory_projection_service.py:518-535`, `agent_team_campaign_service.py:276-280`, `operations_health_service.py`
- Modify: the fakes in `tests/agent_teams/test_github_dispatch_scheduler.py:63-69`, `test_github_dispatch_service.py:1267-1277` and the others that the full suite finds: explicit `ReadyList` results and the client of D9's fixture
- Test: `tests/agent_teams/test_dependency_switch.py`

**Behaviour**
- The scheduler makes the gate, and the parameter has no `None` any more. **Remove:** `list_issues_with_label` and its first page, `_pending_issues_by_number`, the old mark rule in SQL, the old label branch for unstarted items, the old claim's `attention_disposition = None`.
- `pending_dispatch_allowed()` becomes D9's and D12's condition. The owner's queue position and the dispatch order use it, so a held item has no position.
- `poll_scope` calls `withdraw_absent` after the admission commit. `_reconcile_closed_issues` takes the confirmed issues from the ready list and does not read them again.
- **A failed ready list stops only new work.** `poll_scope` then admits, withdraws, evaluates and dispatches nothing in this round, and the finding `ready_list_unreadable` opens after three rounds. The other stages of the same scope (`monitor_dispatched`, `monitor_continuation`, verification, recovery) and the other scopes run as today. The same is true when `poll_scope` writes nothing because its scope changed (`:476-489`). `GithubRateLimited` still ends the round, as today.
- The first poll after the upgrade evaluates before it dispatches.

**Tests to write first**
- `test_first_poll_after_the_upgrade_holds_before_it_dispatches`, `test_ready_issue_101_starts`.
- `test_no_request_per_waiting_item`: 40 pending items, the number of requests does not grow with them.
- `test_failed_ready_list_keeps_monitoring_and_verification`, `test_failed_scope_does_not_stop_the_other_team`.
- `test_held_item_does_not_take_the_builder_or_a_place`: it is first in the order, the free one starts and is position 1.
- `test_label_removed_while_paused_is_withdrawn`, `test_recovery_only_mode_is_unchanged`.
- `test_production_never_runs_without_a_gate`: builds the scheduler as `main.py` does.
- The whole backend suite.

**Removal probes:** the hold in the selection; the continued monitoring.

**Must not change:** routing, difficulty, priority order, workspace choice.

- [ ] Write the tests, see them fail, implement, run the whole backend suite
- [ ] Commit `feat(dependencies): hold work until its blockers are delivered`

## D13: Leaders stop keeping a dependency list

**Depends on:** D14b, D17. The factory must hold and release by itself, and name a stopped item that can be retried, first.

**Files and text**

| Where | Now | Then |
|---|---|---|
| `github_dispatch_service.py:2232-2253`, `_leader_unblock_instructions` | "DEPENDENCY UNBLOCKING": build a map from issue text, retry stopped items | "DEPENDENCIES: The factory reads GitHub's 'blocked by' links and starts each item when its blockers are done. Do not keep a list and do not retry an item because a blocker closed, unless its reason says that it can be retried. To change an order, ask for the link to be changed on GitHub. Reasons are in `synth_city_list_work_items` and the backlog coordination read." |
| same function, "PR REVIEW LOOP" and later | review loop, unfinished owner work | **unchanged** |
| `github_dispatch_service.py:4861-4910`, `notify_blocker_merged` | lists stopped items and asks for retries | "Merged: issue #N. The factory starts what was waiting for it and names a stopped item that can be retried." |
| `mcp_shim/agent_mail_server.py:1613-1619`, `synth_city_list_work_items` | "per your dependency map" | "List this team's work items, their state and what they wait for." |
| `mcp_shim/agent_mail_server.py:1686-1692`, `synth_city_retry_work_item` | "whose blockers are now resolved … prerequisite #816 merged" | "Request a new attempt of a stopped item after its cause is fixed. Not for dependencies, unless the item's reason says that it can be retried." |
| `mcp_shim/agent_mail_server.py:1704`, `synth_city_get_backlog_coordination` | "Reconcile reviewed dependency/milestone gates" | milestone gates only |
| `github_coordination_service.py:581` | "reviewed dependency/milestone packet" | "reviewed milestone packet"; say that links are the factory's job |
| `docs/autonomy.md:64-67` | "The Leader still handles dependencies written in prose. Keep dependent issues unready" | label every prepared issue at the start; the link holds it |

- `GithubWorkItemResponse` and the coordination read get D15a's projection as `dependencies`, for the member who asks. The Mail shim names its fields one by one (`:1640-1660`), so it needs the new field there too. **The raw `dependency_hold` never leaves the service.**
- Keep the Mail kind `github_dispatch_blocker_merged` (`agent_mail_service.py:77`), its subject and its payload keys. `escalated_items` becomes an empty list: released clients and running agents may read it.
- Regenerate, do not edit: `integrations/pi-agent-mail/manifest.ts` (`scripts/generate-pi-mail-manifest.py`) and `app/services/tool_catalog_schemas.json` (`scripts/tool-catalog-schemas.py`).
- `synth_city_report_backlog_assessment` keeps the value `dependency_blocked` for running agents.
- Agents that are running keep their old instructions until they are launched again. The release notes say so.

**Tests to write first**
- `test_no_leader_text_asks_for_a_dependency_list`: scans the bootstrap text, the merge notice and every tool description for "dependency map", "Blocked by #", "prerequisite #", "blockers are ALL".
- `test_review_loop_and_owner_followup_text_is_unchanged`, `test_merge_notice_names_no_retry`.
- `test_mail_answer_hides_an_outside_blocker`: searches the raw tool answer for its name, title and number.
- Update the tests that pin the old text: `test_github_dispatch_service.py`, `test_agent_team_api.py`, `test_github_recovery_gate.py`, `test_v17_legacy_consumer_matrix.py`, `tests/agent_mail/test_dispatch_status_tool.py`. Change only the dependency part.

- [ ] Write the tests, see them fail, implement, run the whole backend suite
- [ ] Commit `feat(dependencies): Leaders no longer keep a dependency list`

## D14a: Cycles and the health finding

**Depends on:** D6b, D9.

**Files:** `app/services/dependency_rules.py` (`find_cycles`), `dependency_display_service.py`, `dependency_gate.py`, `operations_health_service.py`; `frontend/src/features/factory/components/OperationsFindings.tsx:23` (the words of all new findings of D4c, D11, D14a and D17); `tests/agent_teams/test_dependency_cycles.py`

- `find_cycles(edges: Mapping[IssueKey, Collection[IssueKey]]) -> list[tuple[IssueKey, ...]]`: strongly connected components with more than one issue, or an issue that blocks itself. Iterative, not recursive. Sorted by the lowest issue.
- **Edges are the undone results of the evaluations** (D6b and the stored holds), whatever GitHub's state of the issue is. So a cycle through a closed issue with unfinished factory work, an unlabelled issue or another repository is found. A done blocker is no edge.
- `load_cycles(db, scope_ids)` gives each cycle once. It is display only: the issues of a cycle hold each other as `blocked`.
- **Health:** `dependency_links_unreadable`, one per scope, after 5 polls in a row with an unread item. The detail names up to 10 issues of that scope. It closes at the first poll that reads all. During a known GraphQL cooldown the detail says until when.

**Tests to write first**
- `test_cycle_of_two_and_three`, `test_self_link`, `test_two_cycles_are_two_entries`, `test_done_blocker_breaks_the_cycle`, `test_cycle_through_a_closed_stopped_item`, `test_1000_issue_line_does_not_overflow`.
- `test_issue_behind_a_cycle_waits_for_it`: its reason is `blocked`.
- `test_finding_opens_after_five_polls_and_closes`, `test_one_bad_poll_is_quiet`.

**Removal probe:** "done blockers are no edges".

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): find cycles and unreadable links`

## D14b: The attention list

**Depends on:** D12, D14a, D15a.

**Facts:** the summary leaves out every marked item (`agent_team_summary_service.py:240-243`), and its cache has no reader in its key (`:405-421`). The Go client validates the codes of `attention` (`clients/synth/internal/factory/team_attention.go:214`), so a new field is needed. A stopped item with a pull request, an open approval or a continuation refuses a retry (`retry_eligibility`, `github_dispatch_service.py:420-435`).

**Files:** `app/services/agent_team_summary_service.py`, `app/models/factory_schemas.py`; `tests/agent_teams/test_dependency_attention.py`

`dependency_problems: [{scope_id, repository, reason, issue_numbers, work_item_id?, blocker?, text, action?}]` and `dependency_problem_count`, both optional.

- One entry per cycle, with all its issues. One entry per pair of issue and blocker for the reasons with "attention" in the table above, for held items and for campaign issues without a work item. A started item only has its warning (D15b).
- **`label_missing`:** one entry per blocker that is an open campaign issue without the ready label, without a current work item and without an undone blocker, while labelled work waits for it: "#123 has no ready label and #124 waits for it". An original that was split by hand appears here when its parts are done, which is the moment to close it.
- **`dependency_done`:** for a **stopped** item with a `waiting` mark whose issue is done. They come from their own query, because the summary leaves marked items out, and they are the exception to the rule for started items. `retry_eligibility` chooses the text: "#123 is done. This item can be retried.", or what must happen first: its pull request, its open approval or its continuation.
- At most 64 entries, `dependency_done` first, then cycles, then the rest by issue. `dependency_problem_count` has the full number. The Work page shows every one of them: D15b's filter `dependency=true` has a cursor.
- **The cache keeps the raw evaluations. The projection for the reader (D15a) runs after the cache.** The team and repository filters and a Supervisor's team limits apply as for the other lists.

**Tests to write first**
- `test_cycle_is_named_once`, `test_problem_of_an_issue_without_a_work_item`.
- `test_unlabelled_blocker_without_work_is_named_once`, `test_unlabelled_blocker_that_waits_itself_is_quiet`.
- `test_stopped_waiting_item_returns_when_its_dependency_is_done`, `test_text_follows_retry_eligibility` (pull request, approval, continuation).
- `test_65th_problem_is_counted_and_reachable`.
- `test_limited_reader_after_a_full_reader` and the reverse order, from one cache: search the raw JSON.

**Removal probes:** the projection after the cache; the query for marked items.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(dependencies): name what someone must do`

## D15a: One projection that knows its reader

**Depends on:** D5a. **It merges before any item that shows a structured reason.**

**Files:** create `app/services/dependency_projection.py`; `app/models/factory_schemas.py` (the shared types); `tests/factory/test_dependency_projection.py`

```python
@dataclass(frozen=True)
class Reader:
    repositories: frozenset[str] | None         # names in lower case; None: every repository of the factory

async def reader_for(db, principal) -> Reader   # signed-in user, Supervisor, Mail member or internal caller
def project(evaluation: Evaluation, reader: Reader, *, held: bool) -> DependencyInfo | None
def project_cycle(cycle, reader) -> CycleInfo
```

- `DependencyInfo`: `{state: "held" | "warning", reason, text, blockers: [{repository?, number?, title?, url?, reason, text, hidden}], read_at}`. A done blocker is not listed.
- **Who sees what:** a signed-in user sees every repository scope of the factory. A Supervisor and a Mail member see the scopes of their teams. For everything else: `hidden: true`, the text "Waiting for an issue in another repository", and no repository, number, title or address, also not in an id, a cycle or a list of numbers.
- An unknown principal sees only the item's own repository.
- Raw evaluations are for services only. A test scans the response models for the field `dependency_hold`.
- `status_note`, health findings and logs are shared by all readers, so they always use the hidden text.

**Tests to write first:** one per reason; `test_hidden_blocker_leaves_no_trace` (raw JSON: name, title, number, address); `test_cycle_with_an_outside_issue_is_cut_for_a_limited_reader`; `test_each_kind_of_reader`; `test_unknown_principal_sees_the_least`; `test_no_response_model_has_the_raw_hold`.

**Removal probe:** the filter, in `project` and in `project_cycle`.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(dependencies): one projection for every reader`

## D15b: Reasons in the Work API

**Depends on:** C4, D14a, D15a.

**Files**
- Modify: `app/models/factory_schemas.py:210,286`; `app/services/factory_projection_service.py:59-108,452-497,872-937`; `app/api/v1/factory.py:441-459`; `app/services/github_work_item_projection.py` if it builds the legacy row
- Test: extend `tests/factory/test_factory_projection_reasons.py`, `test_factory_api.py`

**Response**
- `WorkProjection.dependencies` and `WorkNotStartedIssue.dependencies`, optional, from D15a. The list, the details page and the not-started list get the reader. `_shared_projection` keys on it, or projects after it.
- The source is the stored hold for a pending item, else the display decision (D6b), else nothing. An item in a cycle has the reason `cycle` and all its visible issues.
- `state` is `held` when `pending_dispatch_allowed()` refuses the item because of the hold, and for an issue without a work item. A started item with an undone link has `warning`: "Started before #123 was linked". A finished item has no `dependencies`.
- A held item keeps `category = "queued"` and `dispatch_status = "pending"`. Its `waiting` gets `actor: "unknown"`, `reason_code: "dependency_hold"` and the text as `summary`. Released clients show the summary only.
- `pending_reason` and `WorkNotStartedIssue.reason` keep their values. "Label missing" is `dispatch_label_missing`, which exists. An issue with links and no label shows both.
- A new query parameter `dependency=true` lists everything that D14b counts, with the existing cursor. It is not a new `category`, because released clients read that list.

**Tests to write first:** one per reason, with and without a work item; `test_unlabelled_issue_shows_label_and_blocker`; `test_warning_for_started_item`; `test_details_hide_what_the_list_hides`; `test_two_readers_in_both_orders`; `test_filter_reaches_every_problem`; `test_old_fields_are_unchanged` against a recorded v4.6.1 response.

**Removal probe:** the reader in the key of the details page.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(work): say what an item waits for`

## D16: Reasons in the Work table and the attention list

**Depends on:** C5, D14b, D15b.

**Files**
- Modify: `frontend/src/types/factory.ts`, `agentTeams.ts`; `components/WorkTable.tsx:16-60,137-145`; `components/WorkResults.tsx:97-126`; `components/overview/needsYou.ts` (beside the CI rows, `:97`); `pages/WorkDetailPage.tsx`; `waitingActor.ts`
- Test: `frontend/tests/work-list.test.tsx`, `overview.test.tsx`; `frontend/e2e/lane-a/work-list.spec.ts`; seed in `scripts/e2e/scenarios.py`

- The state column shows the text from the API. One component `DependencyReason` draws it for work items and not-started issues, with a link per blocker. Text and an icon, not colour alone.
- Several blockers: "Waiting for #12, #14 and 3 more". **The rest opens in place with a button**, because an issue without a work item has no details page. The details page lists all.
- The attention rows come from `dependency_problems`. A cycle is one row. The link goes to the item, or to the issue on GitHub when there is no item. When there are more than the list has: "and 12 more" with a link to the filtered Work page.
- A field that is absent changes nothing: an older controller shows today's page.

**Tests to write first:** each reason; a hidden blocker has no link; a cycle is one row; all blockers of a not-started issue can be opened, by keyboard and at 390 px; "and 12 more" leads to the filtered page; two teams with the same issue number have two keys. They run without the chain view.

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

**Depends on:** D5a (the types `IssueLinks` and `Evaluation`).

**Files:** Create `app/services/campaign_chain.py` (pure, no database, no GitHub). **Test:** `tests/factory/test_campaign_chain.py`

```python
ChainState = Literal["delivered", "under_way", "ready", "blocked", "label_missing", "needs_attention"]

@dataclass(frozen=True)
class ChainIssue:
    key: IssueKey; title: str; labels: tuple[str, ...]
    states: frozenset[ChainState]; done: bool
    delivery_note: Literal["closed_without_delivery"] | None      # an explanation, not a seventh state
    owner: str | None; work_item_id: int | None
    links: IssueLinks; evaluation: Evaluation | None

def build_chain(issues: Sequence[ChainIssue], lanes: Sequence[str]) -> Chain
```

- **Shown state:** the last one of the list above that applies. `states` keeps all.
- **Columns:** the longest path from a start, over links between the placed campaign issues. Start = 0. Delivered issues have a column too.
- **Lanes:** the lane labels in the order of the team's slots, without repeats. An issue with several takes the first in that order. An issue with none goes to the lane "Other", last. Without lane labels there is one lane.
- **Rows:** issues in one column and lane are stacked by number.
- **Not placed:** issues in a cycle, and all issues behind them. They are in `problems` with their numbers. Every campaign issue is in `stations` or in `problems`, never in neither.
- **Outside blockers:** not done and not in the campaign, once each, in a separate list with the issues they hold. They get no column and do not count.
- **Longest remaining chain:** the path with the most issues that are not done. A done issue in between has weight 0 and stays on the path; done issues at its ends are cut. Equal length: compare the two lists of numbers, the lower one wins. None left: an empty chain. Unplaced issues are not in it, and `longest.incomplete` is true when there are any.
- Work through the graph in topological order. 1,000 issues with 5,000 links must take less than a second.

**Tests to write first:** a line, a diamond, two separate chains, a join; `test_delivered_in_the_middle_joins_but_does_not_count`; `test_closed_without_delivery_is_drawn_as_delivered_with_its_note`; `test_tie_takes_the_lowest_numbers` (shuffled input, same output); `test_state_precedence` (every pair); `test_lane_order_and_several_labels`; `test_cycle_and_what_is_behind_it_are_listed`; `test_every_issue_appears_exactly_once` (random graphs); `test_outside_blocker_is_listed_once`; `test_large_graph`.

**Removal probe:** the "exactly once" test fails when the list of issues behind a cycle is dropped.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(chain): compute columns, lanes and the longest chain`

## V3: The chain API

**Depends on:** D15b, V2.

**Files**
- Create: `app/services/campaign_chain_service.py`
- Modify: `app/api/v1/factory.py` (beside `:539`), `app/api/v1/read_authority.py:85-130`, `app/models/factory_schemas.py`
- Test: `tests/factory/test_campaign_chain_api.py`; extend `tests/users/test_supervisor_reads.py`

`GET /api/v1/factory/campaigns/{campaign_id}/chain?scope_id=`. Authority `user`, and `SUPERVISOR_READS` with `_CAMPAIGN`, like `/snapshot`. It reads the database only. The computed chain is cached for all readers, and **D15a's projection runs after the cache**, for the reader who asks.

**Response** `CampaignChainResponse(FactoryEnvelope)`:
- `campaign: {id, selector, status}`; `repositories: [{scope_id, repository}]`; `scope_id` (null when the team has several and none was chosen: then the rest is empty);
- `note` (as in C3b), `observed_at`, `links_read_at` (the oldest);
- `lanes: [str]`; `stations: [{issue_number, title, url, column, lane, row, state, states, delivery_note?, owner, work_item_id, dependencies?, waits_for: [int], outside: [str]}]`, `dependencies` as in D15b;
- `links: [{from, to, longest: bool}]`;
- `outside: [{id, hidden, repository?, issue_number?, title?, url?, reason, holds: [int]}]`;
- `longest: {issue_numbers, length, incomplete}`;
- `problems: [{reason, text, issue_numbers, blocker?}]`; `unplaced: [{issue_number, title, url, state, states, problem}]`.

**Facts**
- Issues and groups: C3a's membership and partition, for a finished campaign with its end. Links: D6a. Decisions: the stored hold of a pending item, else D6b, as in D15b.
- An issue is `delivered` by the partition. A campaign issue that is closed as completed without a delivery is drawn as `delivered` too, because rule 4 calls it done, with `delivery_note`.
- `ready`: labelled, no hold, not started. `blocked`: any undone blocker, also for an issue without a label, which then has both states.
- A delivered issue that was reopened and holds others (`blocker_reopened`) also has `needs_attention`, so that state is shown. It still does not count in the longest chain.
- Codes: `404 resource_not_found` for an unknown campaign or a retired team; `422 invalid_filter` for a scope of another team. GitHub being down never gives an error.
- The `id` of an outside blocker is `outside-1`, `outside-2`, in the order of the response, never its number.

**Tests to write first:** `test_two_repositories_ask_for_a_choice`; `test_no_reading_yet`; `test_never_calls_github`; `test_chain_and_work_page_agree_on_states`; `test_team_that_is_off_has_decisions`; `test_reopened_delivered_blocker_needs_attention`; `test_hidden_outside_blocker` (raw JSON); `test_two_readers_in_both_orders`; `test_scope_of_another_team`; `test_authority`.

**Removal probes:** the scope check; the projection after the cache.

- [ ] Write the tests, see them fail, implement, run `tests/factory tests/users -q`
- [ ] Commit `feat(chain): serve the chain of a campaign`

## V4: The chain view: graph, strip and problems

**Depends on:** C5, V1 approved, V3. It changes files that D16 changes too; either order works.

**Files**
- Create: `frontend/src/features/factory/components/chain/ChainView.tsx`, `ChainGraph.tsx`, `ChainStrip.tsx`, `ChainProblems.tsx`, `chainLayout.ts`
- Modify: `frontend/src/features/factory/pages/WorkPage.tsx:76-104`, `filterHelpers.ts`, `rememberedWorkFilters.ts`, `frontend/src/types/factory.ts`
- Test: `frontend/tests/chain-view.test.tsx`

- A "Table | Chain" switch beside the scope choice. The address keeps it as `view=chain`; no new route. `view` is not sent to the work-items request and does not reset the filters.
- Without a campaign: "This team has no campaign." A team with several repositories: a choice, kept as `scope_id`.
- No graph library. `chainLayout.ts` turns column, lane and row into positions. The lines are one SVG behind the stations; the stations are HTML buttons in reading order.
- Each station: number, title (two lines at most), symbol, state text, owner while under way.
- **The lines of the longest remaining chain are thick.** The width is the mark, not only a colour.
- **Outside blockers are small stations at the left edge,** before the first column, each once, with lines to the issues they hold. A hidden one has no link.
- The strip: "Longest remaining chain: 5 issues" with its numbers, and "This counts issues, not time."
- Problems and unplaced issues are above the graph, as text with links.
- The age of the reading when it is old, with the words of C5.
- Refresh with the page's normal interval. A refresh keeps the scroll position.

**Tests to write first:** switch and address; back button; empty states; every station and unplaced issue is on the page; state text, not only colour; the lines of the longest chain have the thick class and no others do; outside blockers stand left of column 0; `chainLayout` positions for a fixture; a hidden outside blocker has no link; titles with markup are shown as text.

**Must not change:** the table, its filters and its remembered choices.

- [ ] Write the tests, see them fail, implement, run `npm test`, `npm run lint`, `npm run build`
- [ ] Commit `feat(web): the chain view`

## V5: The chain view: selection, fold, phone and browser tests

**Depends on:** V4.

**Files**
- Modify: the `components/chain/` files; create `chainSelection.ts`
- Create: `frontend/e2e/lane-a/chain-view.spec.ts`; modify `frontend/e2e/feature-map.json` (`/work`), `scripts/e2e/scenarios.py`, `scripts/e2e/seed.py`
- Test: `frontend/tests/chain-selection.test.tsx`

- Selecting a station marks everything before and after it. Its details show **every state that applies**, not only the one on the station, the `delivery_note` ("Closed without a delivery"), and "Waits for" and "Holds" with links. Escape clears it. The state is announced with `aria-pressed` and a live text.
- Keyboard: Tab enters the graph once; arrow keys move by column and row; Enter selects.
- "Hide delivered" folds them. Links are drawn through folded issues, with their number on the line. The longest chain does not change.
- Phone: the graph scrolls sideways inside its own box, the page does not. The strip and the problems stay in place.
- Respect `prefers-reduced-motion`.

**Browser tests:** a seed with 60 issues in five lanes, one cycle, two outside blockers and one issue with two states. At 390 and 1440 px, both themes: no station covers another (compare boxes), the outside stations are at the left, the thick lines are thicker than the others (computed style), the details show both states, no page-wide horizontal scroll, text contrast, selection by keyboard only, fold and unfold, the choice of repository. Read the numbers from the real page, not from a picture.

- [ ] Write the tests, see them fail, implement, run `npm test` and the e2e lane
- [ ] Commit `feat(web): select, fold and read the chain on a phone`

---

# Release

## U1a: The check before upgrading

**Depends on:** D3, D5b, D7b.

**Files:** create `app/cli/dependencies.py`; modify `scripts/synth-city` (a command beside `doctor`, `:6-23`); create `docs/guide/dependencies.md`, first part; `tests/installation/test_dependencies_cli.py`

**`synth-city dependencies before-upgrade [--json]`**
- It runs from the **new** source against the **old** database, read-only, with `_read_only_engine` from `app/cli/doctor.py:29`. It uses the same `evaluate` as the poll, D5b with `store=False`, and D7b's `classify_start` instead of the new columns.
- It reads **every configured repository**, also of a team or repository that is switched off, because it may be switched on later. It uses the service's own credential and environment, or says that the credential is missing.
- Output per repository: the issues that would be held, the reason, the blockers, and whether the item is waiting now; the old "waiting" marks and what they mean from now on; the items that D7b will escalate as uncertain.
- It writes nothing, neither in the database nor on GitHub.
- Exit codes: 0 complete, nothing held; 1 complete, some held; 2 a reading failed or was incomplete, or the credential is missing. One failed repository makes the whole result 2, and the others are still listed.

**Documentation, first part:** how to link, label everything at the start, split by hand, change an order, what each reason means and what to do, what the factory asks GitHub for. No "v4.8" promises.

**Tests to write first**
- `test_runs_on_a_v461_database`: made from the v4.6.1 schema; the file's hash is the same afterwards.
- `test_lists_what_the_first_poll_then_holds`: the check and D9's poll with a gate give the same issues for the same facts.
- `test_disabled_team_is_checked`, `test_incomplete_links_fail_the_check`, `test_missing_credential_fails`, `test_uncertain_items_are_listed`.

**Removal probe:** exit 2 for an incomplete reading.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(cli): check dependencies before an upgrade`

## U1b: The check before going back

**Depends on:** D17, U1a. **It is ready before CV-E1,** which tries the way back with the release candidate. SI-B1 tries only what exists on its day.

**Files:** `app/cli/dependencies.py`, `docs/guide/dependencies.md`, `docs/features/repositories.md`, `docs/features/agent-teams.md`, the docs navigation; `tests/installation/test_dependencies_cli.py`

**`synth-city dependencies before-downgrade [--json]`**
- v4.6.1 ignores links, and it starts every issue with the ready label. So the check reads **the complete ready list and the links of every configured repository again**, also of ready issues without a work item, and evaluates them. It does not rely on stored holds.
- **It does not ask anyone to switch a team or a repository on.** For a team that is on, dispatch must be paused. For one that is off, it works from the readings alone, and it says that this one must stay off until its list is empty.
- Exit codes: 0 nothing is left to do; 1 the list below; 2 any reading failed or was incomplete, or a team that is on is not paused. **2 never means "safe".**

| What is left | How to resolve it |
|---|---|
| A ready issue that is held, with or without an item | Take its ready label off. While the team is on and paused, the next poll withdraws the item. |
| The same, in a team or repository that is off | Take the label off. `--withdraw` then withdraws the unstarted items of that repository, with the same function as the poll (D8) and a confirmed reading. |
| An unstarted item with a prepared workspace | As above; the withdrawal releases it. |
| A started item that is pending again with an old mark | v4.6.1 keeps marks and holds it by its own rule, which ignores the branch. If the marked issue is done by that rule and not by ours: end the item, or keep the team paused. |
| A stopped item | Nothing. v4.6.1 shows it as before. |
| Work under way, or a claim without a brief | Let it finish, or stop it. The check lists it until then. |

- `--withdraw` is the only option that writes, and only for repositories that are off or teams that are paused.
- **The last step before v4.6.1 dispatches again** is a second run with exit 0, with dispatch still paused, right before the controller is stopped. The pause survives the downgrade. Someone resumes it in v4.6.1.

**Tests to write first**
- `test_each_leftover_has_its_way_out` (parametrized over the table): after the documented step the check gives 0.
- `test_ready_issue_without_an_item_and_without_a_stored_hold_is_found`.
- `test_disabled_repository_and_team_without_a_leader_can_finish`: nothing is switched on.
- `test_incomplete_reading_is_never_safe`, `test_unpaused_team_is_refused`, `test_label_that_came_back_is_found_by_the_second_run`.
- `test_a_v461_controller_opens_the_upgraded_database`: the old models read and write a row, and the pause is still set.

**Removal probes:** exit 2 for an incomplete reading; the issues without an item.

- [ ] Write the tests, see them fail, implement, run
- [ ] Commit `feat(cli): check dependencies before going back`

## K1: Released clients read the new responses

**Depends on:** D14b, D15b. **Team: clients.** Tests only. If one fails, the backend item is wrong, not the released client.

**Files:** `backend/tests/fixtures/v47_wire/*.json` and `backend/tests/factory/test_v47_wire_fixtures.py`, which writes and compares them (both in this item); `clients/synth/internal/factory/campaign_test.go`, `teams_test.go`; `clients/synth/internal/tui/campaign_view_test.go`; `clients/mobile/test/teams_client_test.dart`, `work_client_test.dart`.

**Facts to hold**
- Go: `available` needs a `not_started_count` (`campaign.go:195-198`). The text "no work remaining" is made in the TUI, when all groups but done are zero and the backlog is known (`internal/tui/campaign_view.go:72-80`). So a decoder test is not enough.
- Flutter: the team card uses `in_scope_count` (`lib/team_models.dart:161-179`); the Work page needs the key `in_scope` (`lib/work_items.dart:161-173`) and reads `display_state.kind`.

**Tests:** one unread repository → "backlog unknown" is **drawn** and never "no work remaining"; before the first reading; a finished count with uncertain issues; a held item; a not-started issue with a reason; a summary with `dependency_problems`. Run them against the code of the v4.6.1 tag as well.

- [ ] Write the fixtures and tests, run `go test ./...` and `flutter test`
- [ ] Commit `test(clients): released clients read v4.7 responses`

## T1a: The four-issue chain, automated

**Depends on:** C4, D14b, D17. **It does not need the chain view.**

**Files:** `tests/agent_teams/test_dependency_chain.py`, `tests/agent_teams/dependency_world.py` (a fake GitHub with issues, links, states, merges and lost replies, and a fake launcher; the poll, the dispatch, the database and the git worktrees are real)

**The story:** A ← B ← C ← D ("B is blocked by A", and so on), all labelled at the start.
1. After each merge the next poll starts exactly the next item.
2. While B runs, C is split by hand. C1 and C2 are created **without** the label. C1 is linked as blocked by B, C2 as blocked by C1, C as blocked by both. Then C1 and C2 get the label, and C loses it. C is withdrawn.
3. C1 starts after B, C2 after C1. D is held during both, and still after both are merged. The attention list says that C has no ready label and D waits for it.
4. Someone closes C as completed. D starts.
5. **Reopening:** B's merge request closes B, but the reply is lost. B is reopened. The closing job leaves it open. C1 is held with "#… was reopened". B is closed as completed again, and C1 starts. A second run closes B as a duplicate: C1 stays held.
6. The branch is moved back once after a merge. The controller is replaced between two polls, and once between the claim and the brief.

**At every step** the Overview, the team row and the Work page show the same count, and no held item has a builder, a workspace or a place in the order. A campaign issue that is closed without a delivery is left out of that count, but it does not hold others.

`test_chain`, `test_split_by_hand`, `test_reopened_blocker`, `test_branch_moved_back`, `test_restart_at_each_step`.

- [ ] Write it, see it fail with the gate taken out, run it
- [ ] Commit `test(dependencies): the four-issue chain`

## T1b: The rehearsal with real agents

**Depends on:** D13, D16, T1a, U1b. By hand, once, by the Supervisor. It takes at least the hour of observation, besides the setup and the recovery steps.

**Files:** `scripts/e2e/dependency-trial.md` (the steps and the result)

An isolated installation (`scripts/e2e-instance.sh` runs no dispatch) with a private test repository and real agents:
- T1a's story, with the split and the reopening done on GitHub;
- take the label off a waiting item and put it back; add a cycle and remove it; rename the test repository once;
- run `before-upgrade` on a v4.6.1 copy, upgrade, and compare with the first poll;
- run `before-downgrade`, go back to v4.6.1, and upgrade again;
- watch the REST and GraphQL use for one hour.

**Passes when** no person marks an issue ready, retries an item or tells the Leader about an order, apart from the split, the closing of C and the reopening. Record times, screenshots and request counts. If the chain view is in the release, compare its states with the Work page in each step.

Do not write names of hosts, people, accounts or private repositories into the result.

- [ ] Do it and record it
- [ ] Commit `docs(dependencies): the result of the rehearsal`

---

# Coverage

| The spec asks for | Item |
|---|---|
| Stored reading, outcomes, 1,000 limit | C1 |
| Own job, budget, paused teams, finishing | C2a, C2b |
| One partition, returned issues, uncertain, old fields | C3a, C3b, C4, C5, K1 |
| Complete ready list, no read per item | D3, D17 |
| GraphQL links and limit | D1, D2 |
| Done rules, merge commits, old and deleted records | D4a–D4d, D5a, D5b |
| Check 1, stored hold, no builder and no place | D9, D17 |
| Check 2 | D10a, D10b |
| Check 3 | D11 |
| Started moment, warning | D7a, D7b, D15b |
| Quiet withdrawal, repository change | D7c, D8, D17 |
| Existing marks | D12 |
| Leader instructions | D13 |
| Cycles, attention, health | D14a, D14b |
| Reasons without the graph | D6b, D15a, D15b, D16 |
| Chain | V1–V5 |
| Upgrade and downgrade | U1a, U1b |
| Trial | T1a, T1b |

# Decisions where the spec is silent

All points are decided. **Corrects the spec** marks a point where its text must change.

1. **A delivered issue that is open again.** *Decided by the Director on 2026-12-23:* an issue that GitHub reports as reopened holds (rule 2a) until it is closed as completed again and its merge is in the branch. Closed as a duplicate or as not planned does not release it. One that merely stayed open after its merge does not hold. Work that has already started carries on. **Corrects the spec:** these two rules stand before "this factory delivered it".
2. **Several deliveries of one issue.** The newest one decides (D4b). If all had to be in the branch, one early merge to a wrong branch would hold the others for ever.
3. **An item ended as "superseded".** Its end event names one merged pull request; for an issue that was split by hand, that is one part only. A superseded end never makes an open issue done. When the issue is closed as completed, that merge must also be in the base.
4. **An issue closed before its item started** is withdrawn quietly, with the reason `issue_closed`. Today it starts, because dispatch reads only the label.
5. **A stopped item marked "waiting for" whose dependency is done** comes back to the attention list, with the action that is really possible (D14b).
6. **A milestone move and return.** The issue gets a new work item. It is not started, and links hold it.
7. **Where the poll asks whether a merge is in the branch.** REST, once per exact pair of commits (D5b). Local git would need a fetch in every poll. The two can disagree about the default branch; D11 finds that.
8. **The request budget** of the count: 600 an hour, and a tenth of the credential's allowance is left for dispatch (C2b).
9. **GraphQL cost.** The spec says 3 points for 100 issues; one measurement gave 1. Nothing depends on it. T1b measures it again.
10. **`queued_count` for released clients** includes the marked items, which are in no old count today. Otherwise the clients' bars are short by them.
11. **`in_scope_count` with uncertain closed issues** is the total. It is `null` today. The number beside it is only in the new field.
12. **A team without a campaign record** but with a milestone or parent issue keeps today's reading, only while its automation runs. "No campaign scope set" is for teams with none of the three.
13. **A withdrawn item** has the status `cancelled`, as history. No new status, because released clients do not know it. The audit event says "withdrawn".
14. **A design accepted without a merged pull request** goes to rule 4, as the spec says for design work.
15. **A campaign issue closed as completed without a delivery.** The count leaves it out, but as a blocker it is done. The chain draws it as delivered and says so in its details. It never counts in the longest chain.
16. **Who may see an outside repository:** as in D15a. A signed-in user can read the work of all teams, so for them it means "a repository of this factory".
17. **A renamed or moved repository** is recognised by GitHub's number for it (D4c). While the factory cannot match a name, the blockers that this can concern hold, with their own reason. Two limits stay, and the guide names them: a name that another repository took over before the upgrade cannot be recognised, and a single issue that was transferred to another repository is a new issue there. **Corrects the spec:** one more reason.
18. **More than 1,000 ready issues** are read completely (D3). The limit of 1,000 is only for the count.
19. **The Leader's assessment values `dependency_blocked` and `waiting_for_prerequisites`** are advice and hold nothing. They stay in v4.7, because running agents use them.
20. **The text of issue #2142** describes an older idea in places. The Supervisor adds a line that the approved design replaces it.
21. **The Work page of a finished campaign.** Each campaign keeps its last stored reading, so "one per repository scope" becomes one per scope and campaign (C1). **Corrects the spec.** Campaigns that finished before the upgrade show their recorded items and no total.
22. **When it is not certain that a builder got its brief,** the item counts as started: it is never withdrawn and never sent again by itself, and a person sees it for recovery. Only items from before the upgrade can be in this state (D7b). **Corrects the spec:** "started" means that the assignment Mail is stored.
23. **A factory pull request whose outcome is not known** holds, also when its issue is closed as completed. Work without a factory pull request keeps rule 4. **Corrects the spec.**
24. **A deferred issue that is in the campaign again.** It counts again when it has a newer work item, or, in a milestone campaign, when a later reading still selects it. The Overview and the snapshots use the same function (C3a), so a snapshot taken after the upgrade can count such an issue that it left out before. Stored snapshots do not change.
