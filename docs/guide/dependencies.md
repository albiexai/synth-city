# Dependencies Between Issues

From v4.7 a "blocked by" link on GitHub holds work. The factory does not start an issue while a blocker is not done, on
any team. No setting is needed.

To see the links of a campaign as a graph, open the [Chain view](/features/work#chain-view).

## Link issues

On GitHub, open the issue that has to wait. In **Relationships**, choose **Mark as blocked by**.

Label every prepared issue with the team's ready label from the start. In the repository settings of a team, this label is
the **Dispatch label**. The factory starts each issue when its blockers are done. GitHub refuses a link
that makes two issues block each other. A circle of three or more issues is possible: all of them stay held until you
remove one of the links.

## Change the order

- Add or remove links.
- A link that you add after a builder received the work does not stop that work.
- To take an issue that has not started out of the queue, remove its ready label.
- Do not remove the label from an issue that a builder works on. The factory then stops that item.

## Split an issue by hand

1. Create the parts.
2. Mark the original as blocked by each part.
3. Remove the ready label from the original. If a builder works on it, the factory stops that item.
4. If the work item of the original stopped, the Leader also ends that item.
5. Close the original when its parts are done.

Until then the campaign count includes the original and its parts.

## When a blocker is done

A blocker is **not** done while this factory has an unfinished work item for it on any team, also a stopped one. An
issue that was closed as not planned or as a duplicate is not done either.

When the factory delivered the blocker with a pull request, the merge must be in the branch that the waiting item starts
from. For a blocker in another repository the merge itself is enough. A pull request of the factory with an unknown
outcome also holds.

When another factory or a person delivered a blocker of the same repository, the same applies to an issue that was
closed as completed. The merge must be in the start branch. These pull requests count, when they are merged:

- the pull request that GitHub names as the one that closed the issue;
- a pull request of the same repository whose description has a closing word of GitHub directly before the number, for
  example `Closes #123` or `Fixes owner/name#123`. GitHub ignores these words for a branch that is not the default
  branch, so the factory reads them itself.

A mention without a closing word does not count. Words in code, in quoted blocks (`>`) or in HTML comments do not count.
Pull requests of other repositories do not count. After a reopening, only pull requests that were merged after the last
reopening count.

One of these merges in the start branch is enough, also when a backport went to another branch. When there are such
merges and none is in the start branch, the item is held. When the factory cannot read all of it, the item is held too,
and the next round tries again.

In all other cases, an issue that was closed as completed is done, for example one that was closed by hand. The factory
does not close an issue again that someone reopened after the merge.

To release an item that is held this way, check the start branch yourself. If the work is there, remove the "blocked
by" link. A branch that was merged with "squash" does not contain the single merges, so the item stays held until you
remove the link.

## Why an item is held

| Shown | Reason code | What to do |
|---|---|---|
| Waiting for #123 | `blocked` | Wait. The item starts when #123 is done. Retry or end a stopped work item of #123. |
| #123 is merged, but not in `<branch>` | `merge_not_in_base` | Bring the merge into that branch, or change the link. |
| The merge of #123 cannot be proven | `merge_unproven` | Look at its pull requests on GitHub. If the work is there, remove the link. |
| #123 was reopened | `blocker_reopened` | Close it as completed again, or remove the link. |
| #123 was cancelled. Remove or replace the link | `blocker_cancelled` | Remove or replace the link. |
| Blocked by an issue that cannot be read | `blocker_unknown` | Give the factory's GitHub credential access to it, or remove the link. |
| The repository of #123 was renamed or moved, and its records cannot be matched yet | `repository_unresolved` | Check the factory's access to the repository, or remove or replace the link. |
| Links not read | `links_unread` | Check the factory's GitHub credential and that GitHub answers. The factory asks again. |

A text can end with more detail:

- **no verified link between the issue and its pull request:** look at the pull request, as above.
- **the factory could not read it on GitHub:** check the factory's GitHub credential and its access.
- **the check needs more requests than one round allows:** wait. A later round asks again. If the text stays, look at
  the pull request.

The text names a blocker of another repository as `owner/name#123`. A reader who may not see that repository gets
"Waiting for an issue in another repository".

The older **waiting** mark on a work item follows the same rules as a link. Unlike a link, it also holds an item whose
work has started.

### The repository was renamed

When a watched repository gets another name on GitHub, its list of ready issues cannot be read any more. Nothing new
starts there, and issues that wait keep their holds. In the same poll the Factory page shows "A watched repository has
another name on GitHub", with both names.

1. Let work that has started finish, and end stopped items. Issues that only wait can stay.
2. Give the primary checkout the new address. Its worktrees use it too:
   `git -C <primary checkout> remote set-url origin https://github.com/<owner>/<new name>.git`. Use the SSH form if the
   checkout has one. With the GitHub App this step is necessary, because the address must have the exact name.
3. Open the repository under **Repositories**. Select **Edit** in **Labels and routing**, enter the new owner or name,
   and save. Change nothing else in this step.

The factory asks GitHub whether the new name is the same repository. If it is, the waiting issues, their holds, and the
records of finished work stay. The next complete list closes the findings.

It refuses the new name while work is active or its start is being prepared. It also refuses it when GitHub does not
confirm the repository, when either name has belonged to two repositories, or when the factory does not have the number
of the old name. In these cases, rename the repository back, or end the waiting work first.

### Limits of renamed repositories

- The factory cannot recognise a repository name that another repository took over before the upgrade.
- A single issue that was transferred to another repository is a new issue there.
- For a blocker that GitHub gives without a repository number, the factory can learn of a takeover up to one hour late.
- Campaign counts include deliveries that were recorded under an earlier name, when GitHub gave the same number for both
  names. They stay separate when a name has belonged to two repositories, or when the team watches both names. The pull
  request statistics of a campaign snapshot do not include them, and show `delivery_history_missing`.

## Findings on the Factory page

The section **Needs a look: operations** shows two problems that stop new work. The Supervisor of the team gets a notice
of each.

| Finding | Kind | When it opens | What to do |
|---|---|---|---|
| The list of ready issues cannot be read | `ready_list_unreadable` | The list of one team's repository failed in three polls in a row. A rate limit of GitHub does not count. | Check that GitHub answers, and the factory's GitHub credential. If GitHub redirects the name, see [The repository was renamed](#the-repository-was-renamed). |
| A new workspace does not contain a merge that its issue needs | `dependency_base_mismatch` | An issue could not start three times in a row. Its new workspace did not contain the merge of a blocker. | Compare the base branch that the finding names with the branch on GitHub. Check that the factory's local copy fetches from that repository. |

While the list cannot be read, nothing new starts there. Work under way goes on, and so do the other repositories. The
first complete list closes the finding. The second finding closes when a new workspace contains the merge, or when the
issue does not need it any more.

The factory counts the three failures in memory. A restart begins both counts again, so after a restart a finding can
open later. A finding that is already open stays open.

## What the factory asks GitHub for

For each repository it reads:

- the open issues with the ready label, and their "blocked by" links;
- an issue by itself, when it waits and is not in that list, and again before the start;
- the issue that a waiting mark names;
- the head of the branch that work starts from;
- the repository's number, to know it after a rename;
- for a blocker with a pull request of the factory: that pull request, and whether its merge commit is in the branch;
- for another blocker of the same repository that was closed as completed: what closed it, the pull requests that
  mention it with their descriptions, and whether their merge commits are in the branch.

One request reads up to 20 such blockers. The factory reads them again in each round and before each start. It keeps only
the answer whether a commit is in a branch head, which never changes. All requests of a round count against one limit.

## Check before upgrading

Before you upgrade from v4.6, see what v4.7 will hold. Run the command from the **new** version's source, before the new
version starts, while the database is still the old one. That source needs its dependencies (`./scripts/install.sh`).

```bash
bash scripts/synth-city dependencies before-upgrade          # add --json for a program
```

The command only reads. It writes nothing to the database or to GitHub. It checks every configured repository, also one
that is switched off.

- Run it as the user of the factory, with the factory's settings.
- It reads `backend/.env` of the source that it runs from, and the environment.
- It does not see a value that only the factory's service holds. Set that value for the command.
- It needs `GITHUB_TOKEN`. A repository that uses the GitHub App also needs `GITHUB_APP_ID` and
  `GITHUB_APP_PRIVATE_KEY_PATH`.
- If that source is not in the factory's folder, set `DATABASE_URL` to the factory's database, with its full path:
  `sqlite+aiosqlite:////path/to/backend/synth_city.db`.

For each repository it lists:

- the issues that would be held, why, and whether they are waiting now;
- the waiting marks, and what they will mean;
- the items for which nobody can tell whether a builder received the work. v4.7 escalates them at its first start.

The list follows the queue of the first poll. It includes a stopped item that the poll tries again. It leaves out a
waiting item that the poll removes from the queue: its issue is closed, or lost its ready label before any builder
received it. The answer is true for the moment of the check.

| Exit code | Meaning |
|---|---|
| 0 | Complete. Nothing would be held. |
| 1 | Complete. Some issues would be held. |
| 2 | Not the whole answer: a reading failed, a credential is missing, or the database could not be read. |
| 3 | Wrong arguments. |

## Check before going back

v4.6.1 ignores links. It starts every issue that has the ready label, also one that v4.7 holds. Before you go back from
v4.7 to v4.6.1, clear what is left. Run the command from the source of **v4.7**, on the database of v4.7:

```bash
bash scripts/synth-city dependencies before-downgrade        # add --json for a program
```

It needs the same settings and credentials as the check before upgrading. It reads the complete list of ready issues and
their links again, for every configured repository. It does not rely on what the factory stored.

1. **Pause new dispatch** for every team that is on. Leave a team or a repository that is off as it is.
2. Run the check. Do the step that it names for each issue.
3. Right before you stop the controller, run the check again, with dispatch still paused. Go on only at exit code 0.
4. Stop the controller and go back. See [Rolling back](/guide/upgrades-and-backups#rolling-back-a-v4-x-upgrade).
5. The pause stays in the database. The answer is true only for the moment of the check. So look at the ready list of
   each team once more, and only then resume the team in v4.6.1.

| What is left | Kind | What to do |
|---|---|---|
| A ready issue that v4.7 holds, with or without a work item | `held` | Remove its ready label. |
| An item that has not started, and its issue is closed or not ready any more | `withdraw` | Team on and paused: wait for the next poll. Off: run the command with `--withdraw`. |
| An item with a prepared start or workspace that no builder received | `prepared` | Remove its ready label. Then as for `withdraw`. This also releases the workspace. |
| An item whose work has started, that waits again with an old **waiting** mark. v4.6.1 takes the marked issue for done. | `mark` | Clear the mark, but only if the work can start safely. Or bring the merge into the branch. Otherwise keep dispatch paused after going back. |
| Work under way, or a start without a result | `under_way` | Let it finish, or stop it. |

A stopped item needs nothing, with one exception. If someone asked for its retry and its work never started, v4.6.1 can queue it again and ignores its links. So the check lists it as `held` while a blocker holds its issue.

Two teams can use the same repository. Then an item of one team can keep an issue out of the other team's list. v4.6.1 can
end that item, for example when the issue moved to another milestone. After that the other team starts the issue. So the
check lists a ready issue for the other team too, as `held`, while a blocker holds it. Only a merged item keeps it out.

`--withdraw` is the only option that writes. It first withdraws the items of kind `withdraw`, and those of kind
`prepared` whose ready label is gone. It does so only in a repository that is off or whose team is paused. Then the check
runs. A repository that is off must stay off until its list is empty. The check says so.

| Exit code | Meaning |
|---|---|
| 0 | Complete. Nothing is left to do. |
| 1 | Complete. The list shows what is left. |
| 2 | **Not safe.** A reading failed or was incomplete, a team that is on is not paused, or something changed in the database during the check. |
| 3 | Wrong arguments. |
