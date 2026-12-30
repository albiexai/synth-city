# Trial of the dependencies with real agents

Issue #2720. Done by hand, once, on 2026-12-26. All times are UTC.

## Set-up

- An isolated installation under a system user of its own, with a copy of a factory's database. It had no credential of the real factory.
- The controller ran `release/v4.7` at `a6bf9298`. Its web pages were a little older (`bd841a5a`).
- A private test repository and a team of four real agents: a Leader, two builders (Claude Code and Codex) and a verifier.
- Sign-in was required. The limit of automatic merges was raised from 5 to 25 a day, on this copy only.

`scripts/e2e-instance.sh` was not used, because it runs no dispatch.

## The story

Four issues, all with the ready label from the start. Each one is blocked by the one before it: A ← B ← C ← D. Nobody told the Leader about an order.

| Time | What happened | What the factory did |
|---|---|---|
| 16:16 | The team is switched on | Only A starts (16:17:42). The others say "Waiting for #…" |
| 16:20:54 | A is merged | B starts 49 seconds later |
| 16:21:43 | C is split on GitHub into C1 and C2, and leaves the queue | C1 and C2 wait. C's item is cancelled. D goes on waiting for C |
| 16:35:51 | B was merged and is opened again at once | C1 is held: "#… was reopened" |
| 16:37 | B is closed as a duplicate | C1 is held: "… was cancelled. Remove or replace the link" |
| 16:37:50 | The controller stops. B is closed as completed. The controller is up again at 16:39:57 | C1 starts at about 16:41, with no help |
| 16:44:24, 16:48:25 | C1 and C2 are merged | D goes on waiting for C |
| 16:53 | D's label is taken off and put back | D's item is cancelled, then waits again |
| 16:57:41 | C is closed as completed | D starts about 75 seconds later and is merged |

No person marked an issue ready, retried an item or told the Leader about an order, apart from the split, the closing of C and the changes to B in the table.

## A circle

- GitHub refuses a link that makes two issues block each other (HTTP 422).
- GitHub accepts a circle of three. With the ready labels on, all three were held and nothing started. With the labels off, the items were withdrawn.

`docs/guide/dependencies.md` said that two issues can block each other. That is corrected (#3236).

## Back to v4.6.1, and up again

| Step | Result |
|---|---|
| `dependencies before-downgrade`, team running | "NOT SAFE": pause dispatch first. It names the one held issue and what to do |
| Pause, label off, one poll, the same command | Nothing left for this team. The exit code stays 1, because the copied database holds items of another team |
| v4.6.1 on the same database | It starts and polls. It ignores the links: two linked issues are ready to start. The pause kept them back |
| `dependencies before-upgrade` from the v4.7 source | It names these two issues, "Waiting for #…" |
| v4.7, first poll | It holds the same two issues, with the same text. The numbers of teams, slots, items, messages and users are unchanged, and the database check is clean |

**Keep the team paused while v4.6.1 runs**, if linked issues have the ready label. v4.6.1 would start them.

## The pages

After the upgrade, the chain view, its API and the Work page agreed for each issue: the delivered ones, the two blocked ones, and the blocker without a ready label ("Label missing"). The chain view could not be compared during the story itself, because its campaign was started later.

## Requests to GitHub

One hour, one repository, 16:52 to 17:52, with the end of the story and the circle in it. The limit is 5,000 an hour for each kind.

| Kind | Last reading in the hour |
|---|---|
| REST | 833 |
| GraphQL | 153 |

The numbers are for the whole account: the factory, the agents and the checks of the person who ran the trial.

## What went wrong

- The first limit of 5 automatic merges a day held B's pull request for 11 minutes. This is the setting's purpose, not a defect.
- One notice about the wake-up of a builder ("wake target stale") came at 16:30. The later starts of that builder worked.

## The repository is renamed

Done by the owner on GitHub, with one issue that waited for another. The controller ran `5f4c89dd`, and the team was paused.

| Time | What happened |
|---|---|
| 23:11 | The name changes. From the next poll on, the ready list cannot be read: GitHub answers with a redirect |
| 23:14:16 | The finding `ready_list_unreadable` opens after three polls. The issue is still held, "Waiting for #…" |
| 23:14:27 | The new name is entered in the repository's settings: refused (409 `scope_identity_in_use`), because an issue waits |
| 23:24 | The finding `repository_renamed` is still not there, although the hourly check of the name was due at 23:21:56 |
| 23:27:18 | The owner has changed the name back. The polls work again and the finding is resolved, with no help |

The work was safe during the whole time. But the factory did not say that the repository has another name, and it did not
take the new name while work waited. Both are in #3267.
