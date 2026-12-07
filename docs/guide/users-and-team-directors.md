# Users and team Directors

Albiex Synth City records factory users and the Directors of each team. The operator key resolves to the first admin. That user cannot be demoted or removed, and the key has Director authority for every team. Human sign-in arrives in [step 2](https://github.com/albiexai/synth-city/issues/1962).

## Roles

| Role | Authority |
| --- | --- |
| Admin | Manage factory settings and users. Add Directors to any team, including themselves. Issue interactive terminal tickets, paste into terminals and terminate sessions on either bridge. |
| Member | Read factory data and create teams. The creator becomes the team's first Director. |
| Team Director | Manage the team's roster, launches, campaign and work settings. Add and remove its Directors. |

Team Directors and members can watch terminals read-only. With sign-in on, they can watch only discovered agent sessions bound to a current team slot; sessions started by hand are admin-only, and a terminal shows its tmux session's current window. See [Agent Bridge](/features/agent-bridge#which-sessions-a-terminal-can-open-and-what-it-shows). Image paste through Agent Bridge requires admin authorization as well as an attachment ticket. The attachment ticket also authorizes its scoped upload, list and delete operations.

A current Agent Mail session cannot supply human authority. Sending an operator key together with a current Mail session to a user-authority route returns `403 director_action_not_via_mail`. Routes that explicitly support agent actions retain their separate Mail authority.

Authorized operator writes record the acting user's ID in new audit events, along with the existing actor kind, reference and access path. Director changes also identify the affected user and team.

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
