# Dependencies, splits and an exact campaign count (v4.7)

Status: **draft, revision 1.** The Director agreed the direction on 2026-12-23. Two independent reviews follow, one after the other, and then the Director's approval. It covers #2142 (dependencies and the chain view), #1287 (splits) and #2621 (the exact count).

## Intent

A Director looks at the factory and sees how much of the campaign is left, what is waiting for what, and which chain of work decides when it ends. The factory, not a person with a list, holds work back until what it needs has been delivered, and keeps doing so when an issue is split halfway.

Success means:

- In a campaign with a milestone or label, the Overview never says "backlog unknown" after the first successful reading.
- Nobody marks an issue ready by hand because another one merged.
- No item starts before the work it depends on is in its base branch, including after a split.

It does not estimate time, and it does not choose the order of independent work.

## Decisions (Director, 2026-12-23)

1. All of it is in v4.7: dependencies, automatic start, the chain view, splits and the count. If the release gets too big, the chain view moves out first.
2. Dependencies come only from GitHub's own "blocked by" links, not from text in an issue.
3. A dependency handled outside the factory counts as done when its issue is closed as completed.
4. For a split, the Leader proposes the parts and their order; the Supervisor or a Director approves in one action; the factory creates the issues and links. What waited for the original waits for all its parts.

## Current state

- **The count** (`agent_team_campaign_service.py`) reads every issue in the campaign's milestone or label at the end of each poll, every 60 seconds by default. The reading is kept in memory and used for three intervals. A restart, an outage, a failing poll or a disabled repository makes the total unknown. One delivery record without a repository also removes the total (`classify_progress`, `uncertain`).
- **Dependencies:** a Leader can mark a pending or stopped item as waiting for one issue number in the same repository (`attention_disposition`, kind `waiting`). `pending_dispatch_allowed()` then holds it until that issue's item is done. It does not read GitHub's links.
- **Splits:** a Leader can record the part numbers on a stopped item (kind `split`). The mark applies only while the item is stopped. The issues are created by hand. The original and its parts are all counted.
- **Creating issues:** the design-review follow-up already creates issues safely after a crash: it writes a hidden marker, records the attempt before the request, and looks for the marker before it tries again.
- **GitHub:** one GraphQL query returns 100 issues with their "blocked by" links, for 3 of the 5,000 points an hour (measured on this repository). REST adds and removes a link.

## 1. The exact count

- **The last complete reading is stored in the database,** one per repository scope, with the selector it was read for and its time. Only a complete reading replaces it. A failed one changes nothing.
- A reading made for another milestone, label or repository is never used.
- **Display uses the stored reading whatever its age.** After three intervals without a new one, the count shows its time: "12 of 40, as of 10:42". The factory's own facts (merged, under way) stay live. A decision never uses an old reading.
- **The reading no longer depends on the rest of the poll.** It runs also when an earlier step fails, and for a repository that is switched off while its campaign is active.
- **A delivery that cannot be matched** no longer removes the total. The closed issues it may belong to are counted as closed without delivery, and a note says how many are affected.
- **Before the first reading** the Overview says "Reading the backlog". A team with nothing to select says "No campaign scope set". A selector that matches nothing on GitHub (for example, a renamed milestone) says so.
- **A split original is not counted** once the split is applied. Its parts are.
- The Overview card, the team row, the Work page, the campaign page and both clients take these numbers from the same fields.

## 2. Dependencies

### Reading them

- Each poll reads the links of every open issue that has the ready label or belongs to the campaign, in the same GraphQL query form, 100 issues at a time. They are stored with the time of the reading.
- For each blocker the factory keeps its repository, number, title, state and closing reason.
- If GitHub reports more links than it returned (a blocker in a repository the token cannot read), the issue counts as blocked by an unknown issue.

### When a blocker is done

The first rule that applies decides:

1. **It was split:** done when all its parts are done, by these same rules. This holds even if someone closed the original.
2. **This factory has an unfinished work item for it:** not done, even if the issue is closed.
3. **It is closed as completed:** done.
4. **This factory delivered it:** done when it merged into the base branch that the waiting item will start from. A merge into another branch does not count, and the reason says so.
5. **Anything else:** not done. That includes an issue closed as not planned or as a duplicate. The waiting item then says that its blocker was cancelled, so that someone removes the link or replaces it.

### Holding work back

- **A link always holds.** An item with an undone blocker is not dispatched, on every team, with no setting. That is what the link means on GitHub.
- The check runs where the factory chooses the next item, in place of today's single-issue check, and once more in the transaction that starts the item.
- **It fails closed.** If the links could not be read in this poll, no new item starts from that repository in this poll.
- **Cycles:** all issues in a cycle are held, and the team's attention list names them once.
- An item that has already started is never stopped by a link added later. It shows a warning.
- A held item takes no builder and no place in the dispatch order. The items behind it can start.

### Automatic start: a simpler form than first agreed

The Director agreed a setting, off by default, that adds the ready label to an issue when its blockers are done. Because a link now always holds, that setting is no longer needed: **label every prepared issue at the start, and the factory starts each one when its blockers are done.** This removes a setting and a GitHub write. It also keeps the meaning of the label: a person has decided that agents may work on this issue. A factory that adds the label itself could start an issue that nobody has finished preparing.

An issue without the label still does not start, and the chain view shows that its label is missing. **This change needs the Director's agreement.**

### The old "waiting for" mark

Existing marks keep working until they are resolved. A new one is refused, and the answer explains how to add the link on GitHub. The mark is removed one release later.

## 3. Splitting an issue

### Proposal

- The Leader proposes a split for an item that has stopped or has not started. An item being worked on must stop first.
- It has 2 to 10 parts. Each has a title, a text, a lane label, an optional difficulty, and the earlier parts it waits for.
- It is refused if a part is empty, if the order has a cycle, or if the item already has an open proposal or an applied split.
- The item is held from the moment of the proposal until it is decided.

### Approval

- The team's Supervisor or a Director sees the exact text that will be published, the order, and what waits for the original. They approve or decline with a reason. A Leader cannot approve.
- Approval is for that exact version. If the proposal, the item or its issue changed, it is refused and shown again.
- Texts are published as written by an agent, so mentions are made inert and the usual checks for secrets apply.

### Applying it

The factory stores the approved split first and then works through these steps. Each is safe to repeat, and a restart continues where it stopped:

1. Hold the original, and end its work item as superseded by its parts.
2. Create each part in the original's milestone, with its labels but **without** the ready label, and a link back to the original.
3. Add the "blocked by" links: the order between the parts, and the original's own undone blockers on every part.
4. Read the links back and compare them.
5. Add the ready label to the parts, if the original had it, and remove it from the original.

No part can start before step 5, so none can start without its links. If a step keeps failing, the attention list names the step; nothing is created twice.

**Afterwards:** the original stays open while its parts are worked on. When all are done, the factory closes it as completed. It cannot be dispatched again.

### Narrowing

A later issue may need only one part. The Leader proposes it, and the Supervisor or a Director changes the link on GitHub. The factory does not guess.

### A split made by hand on GitHub

The factory cannot recognise it. The original is still open, so what waits for it stays held. A Leader records the split with the existing part numbers, the approval is the same, and only the missing links and labels are added.

## 4. The chain view

- A **Chain** view beside the table on the Work page, for one campaign. The controller computes it and the web app draws it, so the clients can use the same data later.
- **Left to right:** a column is the longest path to that issue. Lanes are the team's lane labels, and one lane is used when there are none.
- **States:** delivered, under way (with the owner), ready, blocked, label missing, needs attention. Each has text or a symbol as well as colour.
- **Split:** the parts take the original's place, inside a frame with its title and "2 of 3 parts merged".
- **Outside blockers** appear as small stations at the left, with a link.
- **The longest remaining chain** is the path with the most undelivered issues. It is drawn as a thick line and as a strip above the graph, with its length. Where two are equal, the lowest issue numbers win, so that the picture is stable. It counts issues, not time, and says so.
- **A problem** (a cycle, an unknown or cancelled blocker) has its own place at the top and is never left out.
- **Selecting a station** marks everything before and after it and shows what it waits for and what waits for it. It works with the keyboard.
- Delivered issues can be folded. On a phone, the graph scrolls sideways and the strip stays in place. It must be readable with 60 issues at 390 px and 1440 px, in both themes.
- No graph library is needed: columns and lanes give every position.

The Work table's "Not started" group and the item page show the same reason: "Waiting for #123".

## Who may do what

| Action | Who |
|---|---|
| Add or remove a link | Anyone GitHub allows; the factory only adds links when it applies a split |
| Propose a split | The team's Leader |
| Approve or decline a split | The team's Supervisor or one of its Directors |
| See the chain | Anyone who can see the team's work |

Whoever can edit links on the repository can hold or release work. They can already do that with labels.

## Upgrade

- No setting changes. The first poll after the upgrade reads the links and the count.
- Links that had no effect before now hold work. A check before the upgrade lists the items they would hold.
- The two clients keep working: existing fields keep their meaning and new ones are optional.

## Tests

- **Count:** each cause of "unknown", a restart, a changed selector, an old reading, a split before and after.
- **Done rules:** one test for each rule and each order of rules; a wrong base branch; a blocker on another team, in another repository and unreadable.
- **Holding:** a link removed or added between the choice and the start; links unreadable; cycles; a held item in front of a free one.
- **Split:** a crash after every step; a repeated approval; a changed proposal; a part never ready without its links; nested splits.
- **Chain:** depth, longest chain and problems on fixtures, and the browser tests above.
- **One end-to-end trial** on an isolated instance with a test repository: a chain of four issues, one split in the middle, and no manual step after the start.

## Building order

1. Store and show the count (#2621).
2. Read links and hold work.
3. Splits: proposal and approval, then applying.
4. The chain view.

Steps 1 and 2 are useful on their own.

## Not in this design

Time estimates, dispatch order by longest chain, links between factories beyond the closing rule, automatic narrowing, stopping work that has started, and editing links in the web app.
