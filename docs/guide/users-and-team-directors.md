# Users and team Directors

Albiex Synth City records factory users and the Directors of each team. The operator key resolves to the first admin. That user cannot be demoted or removed, and the key has Director authority for every team. People sign in with GitHub once an admin configures sign-in; see [Signing in to the web UI](#signing-in-to-the-web-ui).

## Roles

| Role | Authority |
| --- | --- |
| Admin | Manage factory settings and users. Add Directors to any team, including themselves. Issue interactive terminal tickets, paste into terminals and terminate sessions on either bridge. |
| Member | Read factory data and create teams. The creator becomes the team's first Director. |
| Team Director | Manage the team's roster, launches, campaign and work settings. Add and remove its Directors. |

Team Directors and members can watch terminals read-only. With sign-in on, they can watch only discovered agent sessions bound to a current team slot; sessions started by hand are admin-only, and a terminal shows its tmux session's current window. See [Agent Bridge](/features/agent-bridge#which-sessions-a-terminal-can-open-and-what-it-shows). Image paste through Agent Bridge requires admin authorization as well as an attachment ticket. The attachment ticket also authorizes its scoped upload, list and delete operations.

A current Agent Mail session cannot supply human authority. Sending an operator key together with a current Mail session to a user-authority route returns `403 director_action_not_via_mail`. Routes that explicitly support agent actions retain their separate Mail authority.

Authorized operator writes record the acting user's ID in new audit events, along with the existing actor kind, reference and access path. Director changes also identify the affected user and team.

## Signing in to the web UI

Sign-in is off until an admin configures GitHub sign-in, and it is off on the live factory at 4.5. With sign-in off, the web UI works exactly as before: there is nothing to sign in to, and `/sign-in` returns to the page it names.

With sign-in on, a page opened without a credential goes to the sign-in page.

- **Sign in with GitHub** uses the GitHub account an admin added for you. GitHub sends the browser back to `/auth/callback`, which removes the code from the address bar before it does anything else. The tab keeps its own PKCE verifier and a random value for each sign-in, and it refuses a callback that it did not start.
- The session is kept in this browser tab only (`sessionStorage`); there are no cookies. A new tab, including one a page opens for you, signs in again.
- The header shows your login and role, with **Sign out**. Signing out ends the session on the server and in the tab. If the server cannot be reached, or does not answer within a few seconds, the tab is signed out anyway and the server ends the session at its idle limit (see below). When a session ends for another reason (it expired, or an admin removed you or ended it), the next page shows "You've been signed out", and signing in again returns you to that page.
- **This GitHub account is not admitted** means no admin has added that account. Ask an admin to add you on the Users page. **Sign in with a different account** asks GitHub to let you pick another account.
- **GitHub didn't answer:** try again in a minute, or use the emergency key. **Sign-in isn't set up correctly:** an admin checks the GitHub OAuth app settings; the Installation page shows what is wrong.

**Use the emergency key** opens the key prompt. The emergency key is for setup and for when GitHub is unavailable, and every action taken with it is audited as the emergency key. While it is in use, the header says "Emergency key · actions audited as such", with **Forget key**. Forgetting the key clears it from this browser tab and has no audit event. Signing in with GitHub clears a key stored in that tab. Every request carries one credential: the session or the key, never both.

Other clients on a factory with sign-in on:

- The TUI needs the device flow, which arrives with its own step 3 work. Until then it reads with the emergency key.
- The Android app does not work until its own sign-in milestone. It never holds the emergency key.

Every page request carries the tab's one credential, including the plugin pages and the backup download, which is saved from the browser after a credentialed request. Three kinds of request carry a credential of their own instead and never the session: Agent Mail reads that act as the tab's Mail identity (its own Bearer), and terminal image attachments and live terminal connections (a short-lived terminal ticket).

## Sign-in session idle limit

Once human sign-in is enabled, `USER_SESSION_IDLE_MINUTES` sets the idle limit. It defaults to 720 minutes and accepts values of 15 minutes or more. The server records session activity at most once every five minutes. The idle rule keeps a session active when its actual inactivity is at most the limit minus five minutes and expires it when its actual inactivity exceeds the limit. Between those bounds, the session may expire up to five minutes early.

## API refusals

| Code | Meaning |
| --- | --- |
| `admin_required` | The operation requires an admin. |
| `not_team_director` | The acting user lacks Director authority for the target team. |
| `last_team_director` | The change would leave a team without a Director. |
| `last_admin` | The change would leave the factory without an admin. |
| `user_exists` | The GitHub login already has a user record. |
| `bootstrap_user_fixed` | The bootstrap admin's role and membership are fixed. |

See the [Directors API](/api/agent-teams#team-directors) for the endpoints.
