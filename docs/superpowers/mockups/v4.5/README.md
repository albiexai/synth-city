# v4.5 screen mockups

These are mockups of the new and changed screens in v4.5, for the builders of installation health (IH-4a, IH-4b) and multi-user steps 2 and 3 (S2-d, S3-a to S3-c).

- **Viewing:** open any `.html` file in a browser. Add `?theme=dark` to the address for dark mode. `png/` has a screenshot of each screen in light and dark.
- **Binding:** they set **layout and copy**. Where a mockup and a plan disagree, the plan wins, and the builder notes the difference in the PR.
- **Palette:** they use the `frontend/src/index.css` tokens only. Tinted backgrounds are a token at low opacity, so build them with Tailwind classes such as `bg-warning/15`, never new colours.
- **Data:** users, teams, numbers and paths are invented examples. The screens are static, so nothing in them is live.

| Screen | File | Item |
|---|---|---|
| Installation checks | `installation-checks.html` | IH-4a |
| Settings in force | `install-settings.html` | IH-4a |
| Installation states: warming up, stale, never stored, derived layout, layout errors, keyless, member, non-Director readiness | `install-states.html` | IH-4a, IH-4b |
| Installation on a phone | `install-phone.html` | IH-4a |
| Autonomy readiness: would block, unknown, warnings, acknowledge with a reason | `readiness.html` | IH-4b |
| Sign in | `sign-in.html` | S2-d |
| Sign in on a phone, not admitted | `sign-in-phone.html` | S2-d |
| Sign-in states: callback, GitHub unavailable, misconfigured, session ended, key rejected | `sign-in-states.html` | S2-d |
| Header: sign-in off, signed in, emergency key with Forget key | `header-states.html` | S2-d, S3-b2 |
| Team page, Director view, with the Directors panel and a refusal | `team-director.html` | S3-a |
| Directors panel states and dialogs | `directors-states.html` | S3-a |
| Team page, member, read-only | `team-member.html` | S3-b2 |
| Team page on a phone, admin not a Director | `team-phone.html` | S3-b2 |
| Users, with the add-user preview | `users.html` | S3-c |
| Users dialogs and refusals | `users-states.html` | S3-c |
| Users on a phone | `users-phone.html` | S3-c |
| First admin claims a GitHub login | `bootstrap-claim.html` | S3-c |
