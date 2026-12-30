# Rehearsal of v4.7: chat with a Supervisor

**Issue:** #2766 (CV-E1). **Dates:** 29 and 30 December 2026. **Result: passed.** All twelve points were tried. The faults that had to be fixed before the release are fixed, and each fix was tried again in the same place.

This report has no message text, ids, or names of hosts, people, accounts or private repositories.

## The installations

- **Rehearsal:** an ordinary installation in its own container, with its own users, processes, tmux sockets and harness logins. It used a throwaway repository, its own Slack workspace, and a copy of a factory's database, prepared while the controller was off. Two people took part, each with a Supervisor: one Claude Code, one Codex.
- **Dedicated factory:** a second container with separate users for the controller and the agents, as `scripts/product-factory` sets them up. It ran without systemd: a script gave the processes the rights of the service units.
- The Codex sandbox does not start in Docker. Its cells of the limits table were run on an ordinary Linux installation.

## The twelve points

| # | Point | Result |
|---|---|---|
| 1 | Each person's messages reach only their own Supervisor | Passed. A GitHub account that is not admitted is refused |
| 2 | Every state of the delivery table | Passed after #3555 |
| 3 | Kill the controller at each point | Passed: nothing arrived twice, and nothing was lost without a notice. Changes made in Slack while the controller was off needed #3557 |
| 4 | Type during deliveries | Passed: nothing mixed, one answer for each message. Fewer deliveries than the 20 of the plan |
| 5 | Take the terminal during a delivery | Passed with Claude Code: the message waited and was delivered once |
| 6 | Confirm and claim, and every way that must fail | Passed: a message in between, another thread, a forwarded message, a "yes" with a picture, a late "yes", a "yes" from before a restart, and a "yes" that nobody claimed |
| 7 | Remove a link, a Director and a user while messages wait | Passed. A removed user's Supervisor stops, and their link ends |
| 8 | Phone | Passed: sign-in, watch, type, stop, launch, resume. An old phone sign-in stays read-only |
| 9 | Marker words | Passed with 44 words. They are only in the table of the messages, not in logs, audit, Mail or the Sessions pages |
| 10 | Back to v4.6.1 and forward again | Passed. No old link, code, message or confirmation works afterwards |
| 11 | The limits table | Passed after #3547 and #3548 |
| 12 | A Supervisor from v4.6 | Passed: both places say that chat needs a fresh start, and after one it works |

Files were tried too: images, PDF and text files, in and out, with both harnesses.

## Separate users

Passed after #3570, #3571 and #3575: start and stop, the restart of the controller, Mail, git and GitHub work, five Slack messages with each harness, and `close_for_downgrade`. The agents' user could not read the controller's settings, database, sign-in or GitHub login, and could not change its code.

## Faults that were fixed in v4.7

- #3547: no Supervisor started on a one-user installation without its own tmux wrapper.
- #3548: the mode "Ask in the terminal" did not ask in every case.
- #3555: a message to Codex could stay in the input line when it filled the input box exactly, or when the folder's path was long.
- #3557: a message that was edited or deleted while the factory was off was carried out in its old form.
- #3570, #3575: on a factory with separate users, the stop of the last Supervisor did not finish.
- #3571: git refused a Supervisor's folder on a factory with separate users.

## Left for v4.8

- #3558: a notice about messages that did not arrive after an outage.
- #3560: the Android app hides the last lines of the terminal when the phone is turned to landscape.
- #3561: smaller texts and notices of the chat.
- #3562, #3563: slow typing and unused width in the web terminal.
- #3564: an admin cannot stop another person's Supervisor.
- #3566: Slack does not say that a Supervisor waits for a permission.

## Limits to know

- The Supervisors of one factory share a system account. Each can open the chat files of the others.
- The text of chat messages stays in the database after going back to v4.6.
- With separate users, a Claude Code Supervisor cannot start while other Claude Code agents run. Codex can.
- `synth-city dependencies before-downgrade` ended with code 2 in the rehearsal, because one team there points at a branch that does not exist. On a real factory, go on only with code 0.
