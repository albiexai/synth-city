# v4.7 chain view mockup

This is the mockup of the Chain view on the Work page, for the builders of DP-V4 and DP-V5 (plan: `docs/superpowers/plans/2026-12-23-v47-dependencies.md`, item DP-V1, issues #2711 and #2860).

**The Director approved this mockup on 2026-12-24, with two changes** (#2711). Both are in it (DP-V1b, #2860). DP-V4 (#2714) starts after #2860 merges.

## The two changes

1. **The details of a selected station show its pull request**, when it has one: the row "Pull request" with a link such as "#131 · Open" or "#131 · Merged". Without one, the row is not there. `selected-pr` has a row and `selected` does not.
2. **The graph opens at the first unfinished issue.** It is scrolled sideways, so that the first column with an issue that is not delivered is at the left, with 36 px of the column before it in view. It starts at the left when everything is delivered or that column is already fully in view. "Hide delivered" opens the graph again. Selecting or closing a station does not: the reader's position stays, and on a phone the selected station is centred, as before. `large` shows it.

- **Viewing:** open `chain-view.html` in a browser. Use the **State** list in the dark bar at the top to change the state, and the button next to it for dark mode. The address takes `?state=<id>` and `?theme=dark`; `?chrome=0` hides the mockup bar. `png/<id>.png` has one state in four labelled views, each at its own size: light and dark at 1440 px wide, then at 390 px.
- **Binding:** the mockup sets **layout and copy**. Where the mockup and the plan disagree, the plan wins, and the builder notes the difference in the PR.
- **Palette:** it uses the `frontend/src/index.css` tokens only. Teal is for delivered and under way, amber for attention, orange for the selection. Amber text on a light surface is a darker shade of the warning token.
- **Data:** teams, repositories, issue numbers, titles and owners are invented. The app header shows the product name. The page is static, so nothing in it is live.

## Four answers

**Where is the longest chain on a phone?** The strip is above the graph, below the problems. It is outside the box that scrolls sideways, so it stays in place. Its issue numbers wrap.

**How does a thick line differ from a selected one?** Width marks the longest remaining chain: 4.5 px instead of 1.5 px. Selection marks everything before and after the station in orange, and fades the rest. Selection never changes a width, so a thick line can also be orange.

**What are the symbol and the text of each state?**

| State | Symbol | Text | Station |
|---|---|---|---|
| Delivered | tick in a circle | "Delivered" | teal border and tint |
| Under way | play in a circle | "Under way · B2" (owner) | teal border |
| Ready | empty circle | "Ready" | plain |
| Blocked | closed lock | "Blocked" | plain, muted text |
| Label missing | dashed tag | "Label missing" | dashed border |
| Needs attention | warning triangle | "Needs attention" | amber border and tint |

**Where do the details of a selected station appear?** On a wide screen they are in a panel at the right of the graph. At 900 px and less they are a sheet at the bottom of the screen, at most 46% of its height. The selected station then moves above the sheet. "Close" or Escape clears the selection.

## States

| State | `?state=` | Item |
|---|---|---|
| 12 issues in three lanes | `lanes` | V4 |
| 60 issues in five lanes, opened at the first unfinished one | `large` | V4, V5 |
| Delivered issues folded; a line shows how many it passes | `folded` | V5 |
| A selected station with two states and no pull request | `selected` | V5 |
| A selected station with an open pull request | `selected-pr` | V5 |
| Problems on top: a cycle of three, a cancelled blocker, links not read | `problems` | V4 |
| Outside blockers, one of them hidden | `outside` | V4 |
| No campaign | `no-campaign` | V4 |
| Two repositories: choose one | `choose-repository` | V4 |
| A reading with its age | `old-reading` | V4 |

## Notes for the builders

- **Outside blockers** stand at the left of column 0, each once. A hidden one has no link, name or number.
- **Not placed** issues are listed with the problems, with their title and state.
- **Long links** run in the gap between two rows, so that no line passes behind a station.
- **A delivered issue inside the longest chain** stays in the strip. The strip says that it is not counted.
- **Copy that the plan does not give:** "This team works in two repositories. A chain shows one repository. Choose one.", "A campaign selects the issues that the chain shows.", "Not placed", "Hide delivered" and "N issues are not placed, so the chain can be longer."
- **Layout:** the page computes columns itself. The product takes `column`, `lane` and `row` from the chain API (DP-V3).
- **Pull request:** the row shows the `pull` field of a station in the chain response (DP-V3, #2713): `number`, `url` and `state`, `open` or `merged`. The plan document does not list this field.
- **Not shown:** loading, a failed request, and a retired team.
