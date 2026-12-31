# Users and team Directors

Use this guide to decide who can sign in, what they can do, and how to recover when Synth City refuses an action. A factory admin manages the installation. A team Director manages work for a team they direct.

## Upgrading or turning on sign-in

From v4.7, every person signs in. Follow the [upgrade procedure](/guide/upgrades-and-backups#upgrading-to-v4-7) first.

- **The first admin.** An upgrade creates the first admin, called the bootstrap admin, and makes it a Director of the existing teams. The teams keep their creator records. On the factory's computer, sign in with a [link or code](#from-the-factory-s-own-computer). You need no GitHub account for this.
- **Other people and other computers.** Turn on GitHub sign-in. Set `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` and an `https` address in `SYNTH_CITY_PUBLIC_URL`. With only some of them, GitHub sign-in is not offered, and the link sign-in still works.
- **Authority.** The server checks the current user's role and, for team actions, their Director assignment. The emergency key is optional and works with the bootstrap admin's authority. Agent Mail sessions and outside tools use their own authority.

## Signing in and out

### Browser

1. Choose **Sign in with GitHub** and use the account your factory admin admitted on **Users**.
2. Finish the sign-in in the tab that started it. Synth City checks the callback against that tab's sign-in and uses PKCE to protect the code exchange. Each sign-in can complete once: a repeated or expired callback is refused with `github_state_invalid`, so start a fresh sign-in. It clears the callback code from the address bar and keeps the session without a cookie.
3. By default, the session belongs to the tab. In a new tab, sign in again. With **Keep me signed in on this computer**, all tabs of the browser share the session. It is full access with your account on that computer.

If you close or reload the page before the sign-in answer arrives, the session that the factory has just made stays unused. Nobody can use it. It ends at its normal limit, or earlier with **Sign out everywhere**.

If you see **This GitHub account is not admitted**, ask an admin to add the account on **Users**, then start again. Choose **Sign in with a different account** if you picked the wrong account.

### From the factory's own computer

The first admin can sign in without GitHub. The command makes a one-time code, on the computer that runs the factory:

```bash
bash scripts/synth-city sign-in               # the link uses the controller's PORT
bash scripts/synth-city sign-in --port 5173   # the web app is on another port
bash scripts/synth-city sign-in --end-all     # end all access of the first admin
```

- **Run it as the user that runs the controller.** For another user, the command stops and names the right one. On a dedicated factory, use `sudo -u <controller user> bash scripts/synth-city sign-in`.
- **`./scripts/dev.sh` runs it for you** when the web app is ready, in a terminal. It prints no link when another program uses the web app's port, or when `--host` names an address without `localhost`. Other computers need GitHub sign-in or an SSH tunnel.
- **Open the link on the same computer,** or type the code in `synth sign in`. The code works once, for 10 minutes, and a newer code cancels it. The command shows it only in a terminal, never in a pipe or a file.
- **The controller must have started once with this version.** The command never upgrades or moves an installation. It says so when the controller has to start first, also when files of an older installation still wait to be moved.
- **`--end-all`** ends every session and browser Mail credential of the first admin and cancels an unused code. A running controller closes the live terminals within 10 seconds. It needs no terminal, and the audit log records it as `user_signed_out_everywhere` with the actor `system`.

The exit code is `0` for success, `2` when the factory is not ready or the user is wrong, and `3` for wrong arguments or no terminal.

Whoever controls the controller's operating-system account can become the first admin this way. The audit log cannot tell which person it was. On a one-user installation, an agent can do it too. A session from a link works only in a [local request](/guide/security#local-requests).

#### The command still says to start the controller first

A factory that keeps its own database inside the old home folder gets this refusal after every start. Stop the controller. Move the database, with its `-wal` and `-shm` files if there are any, out of that folder. Set `DATABASE_URL` in `backend/.env` to the new path. Start the controller, and run the command again.

### Terminal app, devices and Android

- **Device code.** If the factory's GitHub device flow is enabled and your client supports it, start sign-in in the client. Open its verification link in a browser, enter the displayed code, and approve with an admitted account. Leave the client open while it waits for approval. Start a fresh attempt if the code expires.
- **Terminal app (TUI).** Run `synth sign in`, or press `I` on the workboard, and approve the device code. The TUI keeps one session for each factory and then ignores `SYNTH_CITY_OPERATOR_TOKEN`. `synth sign out`, or `O`, signs out.
- **Android app.** The read-only app needs v4.6 or later, HTTPS and GitHub sign-in. An admin shows a QR code under **Installation → Settings in force**; the app scans it, or takes a typed address, and asks you to confirm the factory. Sign-in uses the device flow, so the factory needs `GITHUB_DEVICE_FLOW_ENABLED=true`. The app keeps one read-only mobile session for each factory.
- **Mobile session API.** A mobile client can request a read-only session by sending `{"client":"mobile"}` to `POST /api/v1/auth/github/device/start`. The factory binds that client type to the device attempt and lists the resulting session as `mobile`. Mobile sessions allow GET, HEAD, and `POST /api/v1/auth/sign-out`. The legacy terminal ticket routes allow only `purpose=readonly`, and the Supervisor terminal ticket route only `purpose=watch`, each subject to its usual access checks. A client that also sends `"supervisor_control": true` gets a session that may launch a Supervisor, and stop, restart and type to its user's own Supervisor. The factory fixes this at the start of the sign-in; the poll cannot change it, and an existing session cannot gain it. `GET /api/v1/auth/me` returns it as `supervisor_control`.

### Session expiry and sign-out

A session that is not remembered expires after 12 idle hours by default. The factory can change the idle limit with `USER_SESSION_IDLE_MINUTES`, with a minimum of 15 minutes. Activity is recorded at most once every five minutes, so expiry can occur up to five minutes before the configured idle limit.

The absolute limit runs from sign-in, even while you are active. It defaults to seven days and can be changed with `USER_SESSION_MAX_HOURS`. A device session is capped at 24 hours.

A remembered session lasts 30 days after a link sign-in and seven days after a GitHub sign-in. It has no idle limit, unless you set `USER_SESSION_IDLE_MINUTES`.

A mobile session lasts 30 days by default and has a seven-day idle limit. Set `MOBILE_SESSION_MAX_HOURS` and `MOBILE_SESSION_IDLE_MINUTES` to change those limits. Signing out or removing the user revokes the mobile session.

Select **Sign out** in the header to clear the tab and revoke the session on the server. If the server cannot be reached, the tab still signs out and the remaining server session expires under its normal limits. The sign-in page then says whether the factory ended the session, refused the request or could not be reached. If Synth City detects that your session expired or was revoked while you were working, it sends you to sign-in and offers to return you to that page after sign-in.

**Sign out everywhere** ends every session, browser Mail credential and live terminal of your account.

## Roles and the first admin

- **Admin.** Manages factory settings and users, can add Directors to any team, can stop any Supervisor, and has interactive terminal authority. An admin using a personal session needs a Director assignment to edit or operate a specific team or remove one of its Directors. An admin can add themselves as a Director.
- **Member.** Can view factory work and create a team. The creator becomes its first Director. On another team's page a member can view the team and its work, with the team actions unavailable.
- **Team Director.** A user assigned to a specific team. They can operate that team and add or remove its Directors. The assignment applies to that team only.

**Claim the first admin.** With GitHub sign-in set up, sign in with a link on the factory's computer, or choose **Use the emergency key**. Then open **Users** and select **Claim your GitHub login**. Enter your login, select **Check account**, verify the account shown, and confirm the claim. This links your account to the existing bootstrap admin and preserves its Director assignments. Use **Undo claim** from a link session or an emergency-key session if you linked the wrong account. Undoing the claim signs that account out everywhere.

**Keep someone in charge.** The bootstrap admin cannot be removed or demoted. The last-admin guard protects the remaining admin, and the last-Director guard protects each team, including when a user is removed from the factory. Add another Director to every affected team before removing its sole Director. On your own row in the **Directors** panel, choose **Remove yourself** and read the confirmation before proceeding.

## Who can do what

In this table, both member columns describe a person with the factory role **member**. **Member who directs this team** means a current Director of the target team. **Member who directs another team** means a Director of a different team. The admin column assumes a personal admin session. The emergency key has bootstrap admin and Director authority for every team.

| Scenario | Admin | Member who directs this team | Member who directs another team | Anonymous |
| --- | --- | --- | --- | --- |
| View, create, or operate teams | View, create and delete teams. Direct the target team to edit, launch or pause it. | View and create teams. Edit, launch and pause this team. | View and create teams. This team's controls are read-only. | Sign in to view or act. |
| View or operate a campaign | View campaign progress. Direct the campaign's team to start, change or finish the campaign. | View progress and operate this team's campaign. | View progress. A Director of the campaign's team must operate it. | Sign in to view or act. |
| Watch a terminal or use it interactively | Watch or preview a discovered session. Request an interactive ticket, paste or terminate a session on either bridge. | Preview, or use a read-only ticket for, a discovered session bound to a current slot of this team. | No access to this team's sessions: preview and ticket requests are refused with `admin_required`. | Sign in to get a ticket. |
| Read or change harness settings | Read and change settings. | Ask an admin to read or change settings. | Ask an admin to read or change settings. | Sign in as an admin. |
| Read audit and revisions | Read factory-wide audit events and revision details. | Select a team for audit events. Read team or work-item revision history with sensitive details redacted. | Same team-filtered audit and redacted revision access. | Sign in to view. |
| Open the Users page | Open **Users**, check accounts, add or remove users, and edit roles. A link session or the emergency key is required to claim or undo the bootstrap account. | **Users** is admin-only. | **Users** is admin-only. | Sign in as an admin. |
| Open or change the Directors panel | View all panels. Add a Director to any team, including yourself. Direct that team to remove a Director. | View all panels. Add or remove Directors on this team, subject to the last-Director guard. | View all panels. Ask a Director of this team to remove a Director. | Sign in to view. |

Members need a team filter for audit events, including for a team they direct. Member revision views hide commands, related scope and evidence details, and protected identifiers. Admins can read the stored revision details. Recorded user actions identify the acting user, and Director changes identify the affected user and team.

A read-only terminal ticket lets you watch the session's current window. A member can preview or watch only sessions bound to a current slot of a team they direct. The check repeats at attach, so a terminal closes if the binding or Director assignment has ended. An interactive ticket requires admin authority. Pasting an image also requires an attachment ticket. Ask an admin to watch a discovered session that has no current team-slot binding or belongs to a team you do not direct. [Agent Bridge](/features/agent-bridge#which-sessions-a-terminal-can-open-and-what-it-shows)

Members can read the shared harness directory and operation descriptions. The Users page is admin-only. The shared user directory used by features such as the Directors panel is available to signed-in members, with last sign-in times withheld. [Directors API](/api/agent-teams#team-directors)

When a control is read-only, look for the reason near the control. If a role or Director assignment changed, the page refreshes its permissions on focus and after a refusal. The server checks the current authority when you use an action.

## Using the web UI

1. As an admin, open **Users** and select **Add user**. Enter the GitHub login and choose a role. Select **Check account**, verify the account shown, and confirm the addition. The person can now sign in with that GitHub account.
2. To give that person authority on a team, open the team in **Teams** and select **View Directors**. In the **Directors** panel, choose the person under **Add a Director** and select **Add**. Repeat on each team they should direct.

![Add user dialog showing the verified synthetic GitHub account before confirmation](/images/users-and-team-directors/add-user.png)

As a team Director, use this panel to review and change the team’s assignments. If you have **Remove yourself** on your own row, read the confirmation before removing your assignment. When you are the sole Director, add another person first.

**A Supervisor keeps running when its owner is removed as a Director.** It no longer acts for that team, and its waiting chat messages are cancelled. Its owner can still type into its terminal. If the Supervisor then serves no team, the removal dialog says so. An admin, or a person who removes themselves, can choose **Remove and stop the Supervisor** there. A Director without the admin role gets the information only: ask the owner or an admin to stop it. If you remove the person from the factory, the factory tries to stop their Supervisor. If it cannot verify the terminal’s identity, it marks the session as lost and reports the problem.

**An admin can stop any Supervisor.** On the Supervisor page, select **Stop** next to it under **Every Supervisor**, and confirm. Use your own sign-in in the web app. The terminal client and the Android app have no control for it, and the factory refuses it from a phone session. Only the owner can start it again and type to it. The owner's Supervisor page shows which admin stopped it, the chat that the owner chose for messages from the Supervisor gets a notice, and the audit trail records an admin's stop with the admin's name.

![Directors panel showing the current assignments and the controls for managing them](/images/users-and-team-directors/team-directors.png)

To start a campaign, open **Retrospectives**, select your team under **Team to start**, and choose **Start a campaign**. Enter the GitHub label or milestone and the start time, then type `START` and submit. A signed-in Director uses their session for this action. An admin who lacks the team assignment can follow **Add yourself as a Director** and return to start the campaign.

## Agent Mail authority

| Who is acting | What they can do |
| --- | --- |
| Agent with a current Mail session | The agent roster shows only its own team. The session can perform agent actions permitted for that session and team. A current MCP Mail session can paste an attachment into its own live bound pane, with an attachment ticket. Use a human session for human-only actions. |
| Outside tool never bound to a team | It sees only members of the teams that it acts for, for example as an admin's [default Supervisor](/guide/glossary). A tool that acts for no team sees none. |
| Outside tool acting as a bound Supervisor | The roster contains members and sessions from its current bound teams. It can send only within those teams. If a repository broadcast would include an outside recipient, Synth City refuses the whole broadcast. Explicit team and work-item targets are checked even when nobody would receive the message. |
| Signed-in browser tab | Compose and Reply use a tab actor provisioned from the verified signed-in user. An admin can send to any team. A member can send to teams they currently direct. A role or assignment change affects subsequent sends. A browser actor also bound as a Supervisor remains subject to that binding. |

An unrecorded actor without a Supervisor binding is refused when it tries to send. Scope refusals for sends return a reason without recipient names or IDs. If a send is refused, check the selected team and the sender's current assignment or binding before trying again.

## The emergency operator key

The emergency key (`OPERATOR_TOKEN`) is optional. Use it when you cannot sign in with GitHub or with a link, for example during a GitHub outage away from the factory's computer. It acts as the bootstrap admin and is audited as emergency-key activity. Some pages call it the **Director key**.

In the browser:

- The header indicates emergency-key mode.
- **Forget key** clears the key from that tab. Forgetting the key is a browser-only operation with no audit event.
- A successful GitHub sign-in also clears the key in the tab.
- Browser requests use the session or the key as their user credential.

## Refusals and what to do

### Sign-in and session

| Code or message | What to do |
| --- | --- |
| `signin_required`, `user_session_invalid` | Sign in in this tab. An expired or revoked session, or a removed account, needs a new session. If the account was removed, ask an admin about admission. |
| `local_session_requires_local_request` | This session came from a link. Use it on the factory's computer or through an SSH tunnel, or sign in with GitHub. |
| `local_signin_requires_local_request` | Open the link on the factory's computer or through an SSH tunnel. |
| `local_code_invalid` | Run `synth-city sign-in` again and use the new link or code. |
| `not_admitted` | Ask an admin to add your GitHub account on **Users**, or choose a different account that has been admitted. |
| `github_state_invalid`, `github_code_invalid`, `signin_cancelled` | Start sign-in again and complete it in the tab or client that started it. |
| `signin_not_configured`, `signin_misconfigured` | Ask an admin to check the factory sign-in setup on **Installation**. For device sign-in, also check whether the device flow is enabled. |
| `github_unavailable` | Try again later. An authorized operator can use the emergency key if they need access during an outage. |
| `too_many_signin_attempts`, `slow_down` | Wait before starting or completing sign-in again. Browser start and completion, device start and device polling are each rate-limited per client address. For a device client, follow the polling interval it returns. |
| `expired_token`, `access_denied` | Start a new device-code attempt and approve it with an admitted account. |
| `user_session_revoke_forbidden`, `user_session_not_found` | Members can revoke their own sessions. Refresh your sessions before selecting one, or ask an admin to revoke a different user's session. |
| `read_only_session` | Mobile sessions support watching and signing out, and control of your own Supervisor if you agreed to it at sign-in. Use an authorized browser session for other actions. |
| `supervisor_control_required` | This phone signed in without control of your Supervisor. Sign in again on the phone and allow it. |
| `mixed_credentials` | A phone sent another credential together with its session. Send the session alone. |
| `operator_token_required`, `operator_token_invalid`, `operator_token_unconfigured` | Use a valid session where the action supports it. For key-only actions, ask the operator to check the setup or re-enter the correct key. |

### Teams, users, terminals and Mail

| Code or message | What to do |
| --- | --- |
| `admin_required` | Ask an admin to act. For a member's audit read, select a team. For terminals and previews, choose a discovered session bound to a current slot of a team you direct. |
| `not_team_director` | Ask a Director of the target team to act, or ask for a Director assignment. An admin can add a Director from that team's panel. |
| `director_confirmation_required` | Review the target and enter the confirmation requested by the action. |
| `last_admin` | Add or promote another admin before demoting or removing the last admin. |
| `bootstrap_user_fixed` | The bootstrap admin's role and membership are fixed. To unlink its login, use **Undo claim** with the emergency key. |
| `last_team_director` | Add another Director on each affected team before retrying. |
| `emergency_key_required`, `bootstrap_already_claimed` | Use a link session or the emergency key to manage the bootstrap claim. Check the existing claim before undoing it and linking another account. |
| `user_exists`, `github_login_not_found`, `github_identity_changed`, `github_user_id_required` | Check the account. Open the existing user for a duplicate, or check the account again and confirm the current identity. |
| `User not found`, `Team not found`, `Director assignment not found` | Refresh the Users or Directors list and choose a current entry. |
| `local_request_required` | Register the outside tool on the factory's computer, or through an SSH tunnel. |
| `bind_unverifiable`, `bind_pending` | Only an agent of a team can register for Agent Mail. Launch it from its team. |
| `session_not_found`, `Invalid or expired token` | Refresh the terminal list and reopen the terminal to request a current ticket. |
| `director_action_not_via_mail` | Perform the human action from the signed-in UI or authorized operator path. A Mail session supplies agent authority. |
| `not_team_member`, `supervisor_actor_not_bound`, `external_actor_send_forbidden` | Check the active team, Director assignment, or Supervisor binding. Select a target in the sender's current scope. |
| `session_token_required` | Use a current Agent Mail session for the agent action. |
| `session_token_invalid`, `session_token_closed`, `session_token_stale` | For a person's action, send the request without the Mail token. An agent reconnects Mail. |
| `operator_global_forbidden` | Choose a broadcast audience within the sender's allowed scope. |
| `Missing bearer token`, `Invalid bearer token`, `external_agent_mail_rate_limited` | Refresh the tab's Mail identity or ask the operator to check the tool credential. For a rate limit, wait for the requested interval. |

For the HTTP status, cause, and next step for each changed refusal, see the [v4.5 refusal reference](/reference/v4.5-refusals). The [API authority inventory](/api/v4.5-authority) lists the required credentials by method and path.
