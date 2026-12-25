# Dependencies Between Issues

From v4.7 a "blocked by" link on GitHub holds work. The factory does not start an issue while a blocker is not done, on
any team. No setting is needed.

## Link issues

On GitHub, open the issue that has to wait, and in **Relationships** choose **Mark as blocked by**. Label every prepared
issue with the team's ready label from the start: the factory starts each one when its blockers are done.

To **change the order**, add or remove links. A link added after a builder received the work does not stop it; the item
shows a warning. To take an issue that has not started out of the queue, remove its ready label.

To **split an issue by hand**: create the parts, mark the original as blocked by each part, and remove the ready label
from the original. Close the original when its parts are done. If its work item had stopped, the Leader also ends that
item. Until then the original is counted as well as its parts.

## When a blocker is done

A blocker is **not** done while this factory has an unfinished work item for it on any team, also a stopped one. An
issue closed as not planned or as a duplicate is not done either. When the factory delivered the blocker with a pull
request, the merge must be in the branch that the waiting item starts from; for a blocker in another repository the
merge itself is enough. A pull request of the factory whose outcome it does not know also holds. Otherwise an issue
closed as completed is done. The factory never closes a reopened issue again.

## Why an item is held

| Shown | What to do |
|---|---|
| Waiting for #123 | Nothing. The item starts when #123 is done. |
| #123 is merged, but not in `<branch>` | Bring the merge into that branch, or change the link. |
| The merge of #123 cannot be proven | Look at its pull request on GitHub. If the work is there, remove the link. |
| #123 was reopened | Close it as completed again, or remove the link. |
| #123 was cancelled. Remove or replace the link | Do that. |
| Blocked by an issue that cannot be read | Give the factory's GitHub credential access to it, or remove the link. |
| The repository of #123 was renamed or moved, and its records cannot be matched yet | Check the factory's access to the repository, or remove or replace the link. |
| Links not read | Check the factory's GitHub credential and that GitHub answers. The factory asks again. |

"Waiting for an issue in another repository" means that the reader may not see that repository.

Two limits concern a repository name that another repository takes over. The factory cannot recognise a takeover that
happened before the upgrade. In a cycle, and for a blocker that GitHub gives without a repository number, it learns of a
takeover only at its next hourly lookup, and until then the name stays visible.

The older **waiting** mark on a work item now follows the same rules as a link. Unlike a link, it also holds an item
whose work has started.

## What the factory asks GitHub for

For each repository it reads the list of open issues with the ready label, their "blocked by" links, and the head of the
branch that work starts from. It reads an issue by itself when it is not in that list. For a blocker that it has a pull
request for, it reads that pull request and compares the merge commit with the branch. It also reads a repository's
number, to know it after a rename.

## Check before upgrading

Before you upgrade from v4.6, see what v4.7 will hold. Run the command from the **new** version's source, while the
database is still the old one:

```bash
bash scripts/synth-city dependencies before-upgrade          # add --json for a program
```

It only reads: it writes nothing to the database or to GitHub. It checks every configured repository, also one that is
switched off. Run it as the user of the factory, with the factory's settings. It reads `backend/.env` of the source it
runs from, and the environment. If the new source is in another folder than the factory, set `DATABASE_URL` to the full
path of the factory's database. `GITHUB_TOKEN` is needed, and a repository that uses the GitHub App also needs
`GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY_PATH`.

For each repository it lists:

- the issues that would be held, why, and whether they are waiting now;
- the waiting marks, and what they will mean;
- the items for which nobody can tell whether a builder received the work. v4.7 stops these at its first start for
  someone to check.

The list follows the queue of the first poll. It includes a stopped item that the poll tries again because its issue
changed. It leaves out a waiting item whose issue is closed, or lost its ready label before any builder received it: the
poll removes it from the queue. The answer holds for the moment of the check, so a later change on GitHub can differ.

| Exit code | Meaning |
|---|---|
| 0 | Complete. Nothing would be held. |
| 1 | Complete. Some issues would be held. |
| 2 | Not the whole answer: a reading failed or was incomplete, a credential is missing, or the database could not be read. The other repositories are still listed. |
| 3 | Wrong arguments. |
