# Repositories

A **repository scope** is one team's watch on one GitHub repository. It holds the repository, the base branch, the dispatch label, the primary checkout (the existing local clone), the dispatch workspaces, the required checks and the delivery policy. A team has one repository scope for each owner and name of a repository. Use the same spelling every time: the server keeps the case, so `example/repo` and `EXAMPLE/repo` count as two. A different base branch or label does not make a second scope. Different teams can watch the same repository, so one repository can have several scopes. All slots of a team work for all of its scopes.

[![Two teams and their repository scopes: team A watches repositories Y and X, team B watches repository X, and each team's slots work for all of its scopes](/images/operating-model/repository-scope.svg)](/images/operating-model/repository-scope.svg)

The API calls repository scopes `github-scopes`, for example `/api/v1/agent-teams/github-scopes/{scope_id}`. A repository scope is not a work item scope (the files that one work item may change) and not a configuration scope (user, project or local). The [Glossary](/guide/glossary) defines all three.

Repositories lists repository scopes across teams. The same GitHub repository can appear in several repository scopes. Use the team and scope ID when opening details or related work. Provider filtering here means a configured harness in the team's roster, while Work filtering means an assigned owner's harness.

Read configured enablement separately from effective intake. A team and scope can both be enabled while normal intake is blocked by recovery-only mode, a stopped scheduler or a missing scheduled job. Unavailable runtime evidence stays unknown. A runtime timestamp is separate from the stored last-poll time.

Fresh, stale and never-polled observations describe eligible polling. Paused or blocked intake displays suspended polling; unknown runtime is not silently classified as stale. An error while refreshing keeps the prior observation labelled rather than reporting zero configured scopes.

A same-repository/same-label overlap warning includes other enabled local scope IDs, even outside your current team filter. It warns about independent dispatch authorities; it does not deduplicate issues, merge attempts or prevent concurrent dispatch.

Open a repository from **Repositories** (`/repositories/<scope_id>`) to inspect and edit its settings, workspaces, required checks, delivery policy, and recovery limits (the **Teams → Autonomy** tab also links here via **Manage ›**). Open the scope's work with `scope_id` to browse its queue separately. Navigation does not enable a scope or release a workspace. Team deletion remains server-guarded against enabled automation and in-use work, approvals, revisions and leases; it is not a way to silently stop or clear work.

See [Teams](/features/agent-teams) for team rosters and autonomy controls, [Work](/features/work) for paused pagination and item details, and the [Factory API](/api/factory) for safe observations and the protected setup preflight check.

## Guided configuration

Select **Add a repository** (`/repositories/new`; titled **Set up a repository** once open) for a guided configuration. Each step is separate:

1. **Repository** — enter the owner, name, primary checkout, base branch, dispatch and design labels, and dispatch authentication. **Check access and labels** reads the checkout identity, repository access, labels, base branch and the presence of the selected authentication. It makes no changes. It needs the Director key (`X-Synth-City-Operator-Token`).
2. **Team and roles** — create an inactive team with an explicit Leader slot and worker slots, or use an existing team. An existing team keeps its roster, Leader, policy and activation.
3. **Routing** — set area labels and expertise for each new worker slot. Each new member can also start a charter from a [template](/features/charter-templates). A charter with a placeholder left blocks the save. Overlap advice uses the loaded data.
4. **Policy** — a new scope uses human merge, concurrency 1, one verification retry and no automatic merges. It is saved disabled, even when checks have gaps.
5. **Review** — check **Save configuration only** and select **Save configuration**. Saving does not launch workers or activate the scope. Credentials are not stored in the draft.
6. **Saved setup** — review a current launch plan and launch the selected slots as a separate action. Activation is also separate: it needs a fresh ready check, no shared readiness blockers and acknowledgement of each listed overlap. Enabling the team also resumes its other enabled scopes.

An uncertain create or launch result is reconciled from fresh reads; the page does not repeat the request. Overlap detection is advisory; it is not an atomic ownership guarantee across scopes. Host credential and label procedures remain in [Autonomous GitHub dispatch](/autonomy).

## Test suites

In a repository's scope settings, open **Labels and routing**, then edit **Test suites**. In guided setup, **Check access and labels** can find suggestions from recent GitHub Actions jobs and the repository's language. Select **Add suggested** to put one in the draft. You can edit or remove it before saving. Setup also accepts a manually entered suite.

- Give each suite a unique name and enter its workflow and job names as GitHub reports them.
- Use an optional report file glob, such as `**/junit*.xml`, and an artifact name glob to identify the relevant archive when a run uploads several.
- For a source count, enter repository-relative source globs and choose a detector. Options include pytest, unittest, Jest, Vitest, Mocha, Playwright, Google Test, Catch2, Check, Go, Rust, JUnit and xUnit.
- For a custom detector, use a line-start pattern such as `^\s*TEST_F\(`. The limit is 160 characters. Use literals, character classes and at most one `*`, `+` or `?`. An ending `$` is optional.

Remove every entry and save to clear a scope's suite configuration. API updates preserve the current list when `test_suites` is omitted. Send `[]` to clear it. An empty list means no suites are configured.

### Publish evidence from a test job

For report evidence, have the selected GitHub Actions job publish JUnit XML in an uploaded artifact. CTest supports `--output-junit report/junit.xml`, and Google Test supports `--gtest_output=xml:report/junit.xml`. Configure a report glob such as `**/junit*.xml` to match the files inside the archive. If several jobs or matrix shards run concurrently, give each job's artifact a distinct name and configure a selector that identifies only that job's artifact. Include the run attempt in the artifact name to make reruns easier to identify. Use disjoint report files within the archive.

GitHub publishes artifacts at workflow-run level. The reader matches the repository, immutable head, workflow, exact job and attempt, and requires one eligible artifact created during that job's interval. With overlapping jobs, an explicit artifact name selector is required. Multiple matches give unknown report evidence. A job name can identify a single matrix shard. Job duration uses that job's start and completion times.

The reader accepts ZIP archives up to 8 MiB, with up to 256 entries and 16 MiB of expanded data. Each selected JUnit file is limited to 2 MiB. It reads supported entries in memory and rejects unsafe paths, symlinks, encrypted entries and XML declarations for DTDs or entities.

For a job that uses check output, publish one line in the selected job's GitHub check-run summary. The name must match the configured suite.

```text
test-suite: name=Native tests tests=24 failed=1 skipped=2
```

All counts are nonnegative whole numbers. Failure and skipped counts together fit within the reported test count. A valid line or report that says zero is recorded as zero. When report evidence is unavailable, the reader tries the matching check line, then the configured source detector at the exact commit. The resulting evidence carries its source and any unavailable higher-priority evidence. Job time contributes to test timing only with a positive report or check count.

The static detector counts matching source lines as test definitions. The built-in patterns look for these declaration forms:

| Detector | Declaration form |
| --- | --- |
| pytest and unittest | Python `def test_...` or `async def test_...` |
| Jest, Vitest or Mocha | `test(...)` and `it(...)`, including supported modifiers |
| Playwright | `test(...)` and supported test modifiers |
| Google Test | `TEST(...)`, `TEST_F(...)` and `TEST_P(...)` |
| Catch2 and Check | `TEST_CASE(...)` and `START_TEST(...)` |
| Go and Rust | `func Test...` and `#[test]` |
| JUnit and xUnit | `@Test`, `[Fact]` and `[Test]` |
| Custom regex | The configured line-start pattern |

Use source globs that select the actual definitions. The static reader accepts up to 1,024 matching regular files, 512 KiB per file, and 48 MiB of source per observation. An incomplete read or a glob that selects no regular file gives unknown evidence. A complete read of matching files can establish zero definitions.

The campaign retrospective shows how each suite grew, its CI time and the tests added per pull request. See [Test growth](/guide/factory-audit-and-metrics#test-growth).

Read more about [GitHub Actions artifacts](https://docs.github.com/en/rest/actions/artifacts), [CTest JUnit output](https://cmake.org/cmake/help/latest/manual/ctest.1.html#cmdoption-ctest-output-junit), and [Google Test XML output](https://google.github.io/googletest/advanced.html#generating-an-xml-report).

## Repository settings and workspaces

Each repository page (`/repositories/<scope_id>`) displays two areas:

- **Workspaces:** lists registered dispatch workspaces for the scope, their readiness and lease state, and controls to add, re-probe, or force-release a stale workspace. Before you go back to v4.6.1, [a check](/guide/dependencies#check-before-going-back) names each prepared workspace that is left, also of a repository that is off.
- **Settings sections:** six editable sections plus collapsible **Technical details** (primary checkout, authentication mode, team autonomy status, out-of-tree build hints, link back to the team's Autonomy tab, and **Remove repository**):
  - **Labels and routing:** dispatch label, design label, base branch, design review settings (reference heading, reference label, preview command, seed-data command, viewports), and test suites.
  - **Merging and limits:** merge policy (`human` or `auto`), max concurrent dispatched items, approval rounds, verification retries, automatic merges a day (`max_auto_merges_per_day`), and out-of-tree build settings.
  - **Review hold and effort limit**, **Required checks**, **Delivery policy**, and **Recovery** (continuation policy: enable/disable, revision cap, failed-head caps, scope path and command limits), detailed below.

## Review hold label and effort ceiling

Open a repository under **Repositories** (`/repositories/<scope_id>`) and select **Edit** in **Review hold and effort limit**. The dialog edits nine settings:

- **Review hold label.** The label that holds a pull request until a verifier accepts it. **No hold label (clear it)** removes it. An empty label is not valid.
- **Effort ceiling (minutes).** The most active minutes one item can use. The dialog shows the server's range and default, and refuses a value outside the range or a number that is not whole.
- **Require paths in the first plan (`initial_paths_required`).** Requires an initial implementation plan to list its files explicitly.
- **Amendment safety bounds:** **Approved amendments** (`max_scope_amendments`), **Amendment requests** (`max_scope_amendment_requests`), **Named paths added by amendments** (`max_amendment_added_paths`), and **Companion paths** (`max_companion_paths`).
- **Continuation reasons (`continuation_allowed_reasons`).** Narrows or widens which escalation reasons permit a bounded continuation.
- **Verifier roles (`verifier_roles`).** Controls which slot roles qualify to accept a PR head for automatic merge (default `verifier`).

Widening any safety bound (the four amendment limits, allowed continuation reasons, or verifier roles) displays what the increase permits and asks the Director to type `safety_bounds` to confirm. Decreases and narrowing save with the Director key alone.

The dialog reads the history from the server and shows each change with its time, actor, reason and old and new value. A value that the server hides shows as "changed, value hidden". It needs the Director key to read and to save. A save sends only the fields that changed, with an optional reason, and the history reloads.

## Required checks

Open a repository under **Repositories** (`/repositories/<scope_id>`) and select **Edit** in **Required checks**. The dialog edits the list of CI checks that must succeed on the exact head before a pull request can merge. The list is one field of the delivery policy. The other fields have their own dialog: see [Delivery policy](#delivery-policy).

- **A check** has a name and an app (the default is `github-actions`). The name and the app together are its identity. Add a check, remove it, or move it up or down.
- **Rules of the server, shown before a save.** A name is required and has at most 200 characters. An app uses lowercase letters, digits and hyphens, and has at most 100 characters. The same name and app cannot appear twice. The list has at most 32 checks. The list cannot be empty while the broad checks run on hosted CI.
- **Reason.** A reason is required. It is kept in the history with the new list.
- **A save replaces the whole policy.** The dialog sends the current policy with only the list changed, and the revision that you started from. If the policy changed on the server after that, nothing is saved. The dialog says so, and you can discard your changes to see the current list.
- **History.** The dialog reads the latest 100 changes of the delivery policy. It shows what each change added, removed or reordered, with the revision, the time, the reason and, for an attempt that took over the policy, the attempt.

The dialog needs the Director key to read the history and to save.

## Delivery policy

Select **Edit** in **Delivery policy**. The dialog edits the other fields of the delivery policy. The required checks keep their own dialog. A change applies to the next attempt. It does not grant authority.

- **Choices.** Broad checks (`local` or `hosted`), the accepted base update (`disabled`, `fast_forward` or `merge`) and the owner contact (`reports` or `native`). The accepted base update controls the operator integration-update command only. With `disabled`, that command is refused, and you can still use GitHub's **Update branch** by hand.
- **Timers.** Each timer shows its range in seconds: owner idle time (60 to 86400), owner nudge grace (30 to 3600), owner observation wait (30 to 1800), owner observation resume (60 to 3600) and checkpoint delay report (60 to 86400). Each has a one-line explanation. A timer that the server allows to be unset (all but the resume time) is unset when its box is empty. The observation wait starts after a nudge, when native evidence is unknown. When it ends, the item pauses for the operator. The resume time is the operator's deadline: an unchanged pause can be resumed before it, and the service refuses a resume at or after it.
- **Switches.** Caller inventory required, and regression proof required.
- **Rules of the server, shown before a save.** Each number must be a whole number in its range. An observation wait needs native owner contact. Hosted broad checks need at least one required check. Add the check in **Required checks** first.
- **Reason, revision and history.** These work as in **Required checks**. A reason is required. A save replaces the whole policy and sends the revision that you started from. A stale revision is refused, and you can discard your changes. The history shows every field that changed, from the old value to the new value.

The dialog needs the Director key to read the history and to save.
