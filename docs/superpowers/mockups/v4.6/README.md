# v4.6 screen mockups

This is the mockup of the web Supervisor page in v4.6, for the builders of S6b, S6c and S6d (plan: `docs/superpowers/plans/2026-12-15-v46-s6-web-supervisor-page.md`, issue #2379).

- **Viewing:** open `supervisor-page.html` in a browser. Use the **State** list in the dark bar at the top to change the state, and the button next to it for dark mode. The address takes `?state=<id>` and `?theme=dark`; `?chrome=0` hides the mockup bar. `png/` has the running, typing state in light and dark at 1440 and 390 px wide. `png/states/<id>.png` has every state at 1440 px, light.
- **Binding:** the mockup sets **layout and copy**. Where the mockup and the plan disagree, the plan wins, and the builder notes the difference in the PR.
- **Palette:** it uses the `frontend/src/index.css` tokens only. Tinted backgrounds are a token at low opacity (for example `bg-warning/15`), never new colours. The terminal colours are the `useTerminal` default theme.
- **Data:** users, teams, times, issue numbers and terminal text are invented examples. The page is static, so nothing in it is live.
- **Never shown:** a token, ticket, pane id, PID, checkout path or harness session id. The page shows the harness, model, state, start time, owner, "Waiting for input" and the teams served.

## States

| State | `?state=` | Item |
|---|---|---|
| No Supervisor yet: Launch | `none` | S6b |
| Launch dialog: harness, model, checkout, teams (a team with its own Supervisor is disabled) | `launch` | S6b |
| Launching: the button is disabled until the answer, so a double click sends one request | `launching` | S6b |
| Launch refused with 409: the running session is shown | `already-running` | S6b |
| Starting | `starting` | S6b |
| Running, watching | `watching` | S6c |
| Running, you are typing (you hold the writer) | `typing` | S6c |
| Someone else types: another tab | `other-tab` | S6c |
| Someone else types: a screenshot paste | `other-paste` | S6c, S6d |
| Someone else types: the emergency key, with the audited takeover notice | `break-glass` | S6c |
| You lost typing ("Someone else took over typing") | `writer-lost` | S6c |
| Waiting for input | `waiting` | S6b, S6c |
| Stopped: Resume or Start fresh | `stopped` | S6b |
| Lost: "The pane was lost; launch again" | `lost` | S6b |
| Launch failed | `failed` | S6b |
| An external Supervisor checked in recently: "I stopped it" resends with `confirm_external_stopped: true` | `external` | S6b |
| Terminal closed with 4401: "Sign in needed", typing ends, no retry | `signin-needed` | S6c |
| A Director who may watch (no Type control) | `director-watch` | S6c |
| Not allowed: no terminal, one sentence why | `not-allowed` | S6c |
| Admin: every Supervisor, watch only | `admin-view` | S6d |
| Admin: Supervisors with no owner, assign an owner, with a refusal | `unowned` | S6d |
| Sign-in off: Supervisor is not in the nav; the route says "Supervisor sessions need sign-in" | `signin-off` | S6b |
| Every error code and its fixed text (codes shown for review only) | `errors` | S6b, S6c, S6d |

## Notes for the builders

- **Screenshots:** "Paste screenshot" is enabled only while you type, because a paste needs the writer reservation. The Screenshots card lists attached images, with Delete.
- **Shortcuts:** while the terminal has focus in typing mode, keys go to the terminal only. The app's switcher and leader shortcuts do not run.
- **390 px:** the page never scrolls sideways. The terminal scrolls inside its own box.
- **Not represented:** the close codes 4403 and 4404 and the reconnect after 1001 or 1006 have plan text but no separate state here; they use the same overlay as `signin-needed`.
