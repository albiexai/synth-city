# v4.7 upgrade trial (SI-B1)

Issue: #2650. Date of part 1: 2026-12-26. Controller: v4.6.1, then `release/v4.7` at `bd841a5a`.

**State: part 1 is done except the boxes for a second person and for the complete GitHub settings. Part 2 is open.**

## The copy

- A new OS user with its own home, port and tmux server. Only the database of a v4.6.1 factory was copied. The `.env` was new.
- The script in the appendix ran on the stopped copy. The copy then got a new factory id.
- The GitHub credential could reach only a public sandbox repository. The new user could not open the source factory's
  database, home, settings or tmux socket.
- Ten minutes after the first start: nothing was dispatched, and nothing outside the sandbox was contacted.

## Part 1: a factory that runs without sign-in

| Box | Result |
| --- | --- |
| Check with work in flight | **Pass.** Exit 1. It named all 12 open items, the active team and the 4 agent processes |
| Check after the drain | **Pass.** Exit 0. `dependencies before-upgrade`: complete, exit 0 |
| Start of v4.7 with required sign-in | **Pass.** `/health` answers; the teams answer 401 without a login |
| Sign in with the link | **Pass.** The code leaves the address at once. A second use is refused with a clear text |
| Pages after signing in | **Pass.** 16 pages opened without a refused request, among them teams, history, installation and users |
| Local or remote, 11 cases | **Pass.** See below |
| One item per harness, nobody signed in | **Pass for Codex and Claude Code**, Claude Code with one wake by hand (#3192). See #2627 for the details |
| No key: repository set-up in the web | **Pass.** Saved and disabled, as intended. Two texts still name the key (#3195) |
| No key: outside Supervisor | **Pass.** Registered in the web and bound. `checkin.py` works for its team and gets 403 for another |
| No key: relaunch a team, change autonomy and repositories | **Pass**, as the signed-in administrator |
| Reopen the browser | **Pass.** Still signed in, also after restarts of the controller |
| Mail from the browser | **Pass.** The Leader was woken and answered in 8 seconds. The answer is there after reopening |
| `--end-all` with an open terminal | **Pass.** The terminal closed after 0.1 seconds, and the page asked for a login |
| Half of the GitHub settings | **Pass.** GitHub sign-in is not offered, and the link sign-in still works |
| Second person in a second tab | **Open** |
| Complete GitHub settings, second person signs in | **Open** |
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

**Open.**

## Defects

| Issue | Defect | New in v4.7? |
| --- | --- | --- |
| #3187 | A slot whose first start stops at a question is resumed with a session that does not exist | No |
| #3192 | A wake inside the 30-second cooldown is lost, and the agent waits without end | No |
| #3193 | The upgrade check stays blocked by an old escalated item of a closed issue | Yes, the check is new |
| #3195 | Two pages send the user to the operator key although it is not needed | Yes |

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
