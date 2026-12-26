# v4.7 upgrade trial (SI-B1)

Issue: #2650. Date: 2026-12-26, part 2 from 22:45 to 23:46 UTC. Controller: v4.6.1, then `release/v4.7` at `bd841a5a`
(part 1) and `5f4c89dd` (part 2).

**State: both parts are done. The defects that were found are listed below.**

## The copy

- A new OS user with its own home, port and tmux server. Only the database of a v4.6.1 factory was copied. The `.env` was new.
- The script in the appendix ran on the stopped copy. The copy then got a new factory id.
- The trial team's four agents and three dispatch workspaces worked in folders of the new user.
- The source repository is public, so everyone can read it. A read with the trial's token therefore works and proves
  nothing. A write request to it with that token was refused (403).
- The GitHub credential could change only a public sandbox repository. The new user could not open the source factory's
  database, home, settings or tmux socket.
- Ten minutes after the first start: nothing was dispatched, and nothing outside the sandbox was contacted.

## Part 1: a factory that runs without sign-in

| Box | Result |
| --- | --- |
| Check with work in flight | **Pass.** Exit 1. It named all 12 open items, the active team and the 4 agent processes |
| Check after the drain | **Pass.** Exit 0. `dependencies before-upgrade`: complete, exit 0 |
| Start of v4.7 with required sign-in | **Pass.** `/health` answers; the teams answer 401 without a login |
| Sign in with the link | **Pass.** The code leaves the address at once. A second use is refused with a clear text |
| Pages after signing in | **Pass.** 16 pages opened without a refused request, among them teams, history, installation and users. The settings and the Directors of a team and the repository settings were opened again after part 2, also without a refused request |
| Local or remote, 11 cases | **Pass.** See below |
| One item per harness, nobody signed in | **Pass for Codex and Claude Code**, Claude Code with one wake by hand (#3192). See #2627 for the details |
| No key: repository set-up in the web | **Pass.** Saved and disabled, as intended. Two texts still name the key (#3195) |
| No key: outside Supervisor | **Pass.** Registered in the web and bound. `checkin.py` works for its team and gets 403 for another |
| No key: relaunch a team, change autonomy and repositories | **Pass**, as the signed-in administrator |
| Reopen the browser | **Pass.** Still signed in, also after restarts of the controller. A terminal opened after the browser was started again (checked during part 2) |
| Mail from the browser | **Pass.** The Leader was woken and answered in 8 seconds. The answer is there after reopening |
| `--end-all` with an open terminal | **Pass.** The terminal closed after 0.1 seconds, and the page asked for a login |
| Half of the GitHub settings | **Pass.** GitHub sign-in is not offered, and the link sign-in still works |
| Second person in a second tab | **Pass.** The first tab loaded again as the second person, and its terminal closed at once. A sign-out in the second tab closed the terminal after 0.2 seconds, and the first tab showed the sign-in page |
| Complete GitHub settings, second person signs in | **Pass.** The first administrator was recognised as the same user. The second person was added on the Users page first, then signed in as a member |
| Back to v4.6.1 and up again | **Pass.** Same number of teams, slots, items and messages each time; the integrity check is clean |

**Local or remote.** The link sign-in is offered on `localhost` and through a local tunnel port. It is refused for a public
host name, `X-Forwarded-For`, `Forwarded`, `CF-Connecting-IP`, a foreign `Origin` and the remote-peer mark of the
development server. The controller's port does not answer on the network address. Through the Vite development server it
is offered on the same computer, and refused from another address, also with a forged `Host`.

### What was not clean

- Copied items of the source factory could not finish in the copy. A direct database change closed 10 of them. A real
  factory must finish or end them with their normal action.
- On the second way up the check gave "not yet", because an escalated item of a closed issue has no normal end (#3193).
  The trial went on in spite of it.
  The correction (#3199) was run on a copy of the same database: the item is listed, and it no longer blocks.
- One item stopped because the trial set-up had removed the agents' temporary folder. This is not a fault of the product.
- Copilot CLI, OpenCode 2, Pi and Muse Code did no full item. Each needs its own account. Their registration is in #2627.
  The Director accepted this for v4.7 on 2026-12-26.

## Part 2: a factory with GitHub sign-in on

All five settings were there, the operator key included, for v4.7 and for v4.6.1. v4.6.1 answered `signin_enabled: true`,
and a request without a credential got 401.

Each credential was shown in four forms: as it is, with its stored prefix in front (`local:` or `browser:`), as the whole
stored form, and as the digest alone.

| Credential | v4.7 | v4.6.1, without `--end-all` | v4.6.1, after `--end-all` |
| --- | --- | --- | --- |
| Local session of the administrator | Accepted | Refused | Refused |
| Browser Mail token, before its rotation | Refused | Refused | Refused |
| Browser Mail token, rotated | Accepted | Refused | Refused |
| Second person: signed-out, revoked and expired session, and the Mail token of each | Refused | Refused | Refused |
| For comparison: a live GitHub session of the administrator | Accepted | **Accepted**, as intended | Refused |
| For comparison: the browser Mail token of that session | Accepted | Refused | Refused |

"Accepted" is only for the credential as it is. The three other forms were refused each time.

| Box | Result |
| --- | --- |
| Up again after the way back without `--end-all` | **Pass.** The check gave READY. The live sessions work again, and the ended ones stay refused |
| The second person's Mail | **Pass.** A message that the second person had sent before the way back was still there, with the Leader's answer, also after loading the page again. They were still signed in |
| `dependencies before-downgrade` | **Pass for the trial team.** It did not run before the first two ways back, so a third one was made at 23:46 in the order of the procedure: this check, `--end-all`, v4.6.1, v4.7. Every credential was refused again. The exit code was 1 and not 0, because the check also named ten copied items of the source factory's team, which is switched off. For the trial team nothing was left |
| Data | **Pass.** The same number of teams, items, messages, users and sessions each time; the database check is clean |

**How the credentials were made.** The test sessions came from the application's own `create_session`, not from a browser.
The Mail tokens, the sign-out and the revocation went through the API. The expired session got an end in the past by a
change in the copy's database. The sign-ins with GitHub, the second tab and the second person's Mail were done by people
in a browser. The sign-out with an open terminal was repeated by a script, because no terminal was open the first time.

`--end-all` ended the first administrator's sessions. The session of the second person is not in its scope.

## Defects

| Issue | Defect | New in v4.7? | State on 27 December |
| --- | --- | --- | --- |
| #3187 | A slot whose first start stops at a question is resumed with a session that does not exist | No | Corrected |
| #3192 | A wake inside the 30-second cooldown is lost, and the agent waits without end | No | Corrected |
| #3193 | The upgrade check stays blocked by an old escalated item of a closed issue | Yes, the check is new | Corrected |
| #3195 | Two pages send the user to the operator key although it is not needed | Yes | Corrected |
| #3268 | A button that is held back looks active, and a click says nothing | No | Open |

## Notes for the upgrade guide (SI-D7)

- An upgrade in the same folder needs no new installation of the harness hooks. After a move to another folder, install them again.
- A harness can ask questions at its first start as a new OS user. Start each one by hand once before the team launch.

## Appendix: the script for the copy

It runs only on a stopped copy, never on a factory in use.

```sql
-- Makes a stopped v4.6.1 SQLite COPY harmless before its first start (SI-B1).
-- Run it only on a trial copy.
BEGIN IMMEDIATE;
-- Nothing dispatches.
UPDATE agent_team_presets SET autonomy_enabled = 0;
UPDATE team_github_scopes SET enabled = 0;
UPDATE github_backlog_coordination SET enabled = 0;
-- Production folders are out of reach: no path of the source stays in use.
UPDATE github_workspaces SET enabled = 0, dispatchable = 0, lease_token = NULL, push_token_expires_at = NULL,
  leased_owner_pid = NULL, leased_owner_proc_start = NULL;
UPDATE agent_team_slots SET enabled = 0;
-- No live process of the source is taken for one of this copy.
UPDATE supervisor_sessions SET state = 'stopped', ended_at = COALESCE(ended_at, CURRENT_TIMESTAMP),
  end_reason = COALESCE(end_reason, 'trial_copy') WHERE ended_at IS NULL OR state <> 'stopped';
UPDATE supervisor_writer_reservations SET released_at = CURRENT_TIMESTAMP, release_reason = 'trial_copy' WHERE released_at IS NULL;
UPDATE managed_supervisor_runs SET state = 'stopped', ended_at = CURRENT_TIMESTAMP WHERE ended_at IS NULL;
DELETE FROM agent_pane_bindings;
UPDATE mail_agent_sessions SET closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP), capability_token_hash = NULL,
  wake_enabled = 0, tmux_target = NULL, pane_id = NULL, pid = NULL, bound_pane_pid = NULL, bound_pane_proc_start = NULL;
-- No credential of the source works here.
UPDATE user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE revoked_at IS NULL;
UPDATE mail_external_actors SET revoked_at = CURRENT_TIMESTAMP, revoked_by = 'trial_copy' WHERE revoked_at IS NULL;
DELETE FROM factory_supervisor_binding;
DELETE FROM supervisor_report_grants;
DELETE FROM signin_attempts;
COMMIT;
```
