# Dependencies, splits and an exact campaign count (v4.7)

Status: **draft, revision 2.** The Director agreed the direction on 2026-12-23. Revision 2 answers the first of two independent reviews; the second follows, and then the Director's approval. It covers #2142 (dependencies and the chain view), #1287 (splits) and #2621 (the exact count).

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

- **The count** (`agent_team_campaign_service.py`) reads every issue in the campaign's milestone or label at the end of each poll, every 60 seconds by default. The reading is kept in memory and used for three intervals. A restart, an outage or a failing poll makes the total unknown. So does switching off the repository or the team's autonomy, because no poll runs then. In a team with several repositories, one that cannot be read makes the whole total unknown. One delivery record that cannot be matched to an issue also removes the total (`classify_progress`, `uncertain`).
- **Dependencies:** a Leader can mark a pending or stopped item as waiting for one issue number in the same repository (`attention_disposition`, kind `waiting`). `pending_dispatch_allowed()` then holds it until that issue's item is done. It does not read GitHub's links.
- **Splits:** a Leader can record the part numbers on a stopped item (kind `split`). The mark applies only while the item is stopped. The issues are created by hand. The original and its parts are all counted. An unstarted item cannot be ended as superseded, and a stopped one only with a merged pull request.
- **Creating issues:** the design-review follow-up already creates issues safely after a crash: it writes a hidden marker, records the attempt before the request, and looks for the marker before it tries again.
- **Closing:** after an automatic merge the factory closes the issue as completed, whatever branch the work merged into.
- **Ready issues:** the poll reads at most 100 open issues with the ready label, and reads each waiting item again with its own request.
- **GitHub:** every issue in a REST list carries the number of issues that block it. One GraphQL query returns 100 issues with their "blocked by" links, for 3 of the 5,000 points an hour (measured on this repository). REST adds and removes a link.

## 1. The exact count

- **The last complete reading is stored in the database,** one per repository scope, with the selector it was read for and its time. A reading made for another milestone, label or repository is never used.
- **A reading has three outcomes.** *Complete* replaces the stored one. *Failed* keeps it. *Not found* (GitHub answered, and the milestone or label no longer exists) keeps it and says so by name, because someone must correct the campaign.
- **Display uses the stored reading whatever its age.** After three intervals without a new one, the count shows its time, as the Overview already can: "12 of 40, as of 10:42". The factory's own facts (merged, under way) stay live. A decision never uses a stored reading; finishing a campaign keeps its own live check.
- **The reading has its own job,** apart from the dispatch poll. It runs while a campaign is active or finishing, also when autonomy or the repository is off, and when another step of the poll fails.
- **Several repositories** are added up. One that has never been read is named ("12 of 40, without owner/name") and does not hide the others.
- **A delivery that cannot be matched** no longer removes the total on these pages. A note gives the number of closed issues it may belong to. The rules that retrospectives use for coverage do not change.
- **Before the first reading** the Overview says "Reading the backlog". A team with nothing to select says "No campaign scope set".
- **A split original is not counted** once a reading newer than the split contains its parts. Until then the older count stays, so no total appears that never existed.
- **One result everywhere:** the Overview card, the team row and the Work page use this reading. The Work page no longer fails when GitHub does. The campaign page keeps its snapshots, and a test holds both to the same numbers for the same facts.
- **Clients:** the released terminal client refuses an unknown `backlog_state`, so that field keeps its two values. The new reasons go into a new optional field.

## 2. Dependencies

### Reading them

- **The list of ready issues says which issues have links,** through GitHub's own count of blockers. So admission and "has links" always come from one answer.
- The links themselves are read for those issues only, and for the campaign's issues in the reading of section 1. The GraphQL query takes 100 issues at a time. For each blocker the factory keeps its repository, number, title, state and closing reason, with the time of the reading.
- An answer with any error is a failed reading. If it has fewer links than GitHub's count, the issue is blocked by an unknown issue.
- **The list of ready issues is read completely,** page by page, and also supplies the labels and milestone of each waiting item. This removes today's request per item and the limit of 100. Both matter once a whole campaign is labelled at the start.

### When a blocker is done

The first rule that applies decides:

1. **It was split:** done when all its parts are done, by these same rules, even if someone closed the original.
2. **This factory has a current work item for it, on any team:**
   - *Delivered with a merge:* done when the merge commit is contained in the base branch that the waiting item will start from. Branch names are not compared. Work merged into a release branch therefore releases an item on another branch only once it has reached that branch.
   - *Unfinished, including stopped:* not done, even if the issue is closed.
   - *Ended without delivery:* rule 3 or 4 decides.
3. **It is closed as completed:** done. This is the Director's rule for work outside the factory; it also covers work that a person did by hand.
4. **Anything else:** not done. For an issue closed as not planned or as a duplicate, the reason says that the blocker was cancelled, so that someone removes or replaces the link.

A blocker found done by its merge commit is remembered, so it is not checked again for that branch. **The way out is always the same:** remove or replace the link on GitHub.

### Holding work back

- **A link always holds.** An item with an undone blocker is not dispatched, on every team, with no setting. That is what the link means on GitHub.
- Each poll decides, for each waiting item, whether it is held and why, and stores that. Choosing the next item, the transaction that starts it, and every page use this one answer.
- **It fails closed, and only where it must.** An item whose links could not be read in this poll is held with the reason "links not read". Items without links are not affected.
- **It is never silent.** Links that stay unreadable become a health finding, with GitHub's error. GraphQL has its own hourly limit, which the factory now watches as well.
- **Cycles:** all issues in a cycle are held, and the team's attention list names them once.
- An item that has started is never stopped or held by a link added later, also when it is retried. It shows a warning.
- A held item takes no builder and no place in the dispatch order. The items behind it can start.

### Automatic start: a simpler form than first agreed

The Director agreed a setting, off by default, that adds the ready label to an issue when its blockers are done. Because a link now always holds, that setting is no longer needed: **label every prepared issue at the start, and the factory starts each one when its blockers are done.** This removes a setting and a GitHub write. It also keeps the meaning of the label: a person has decided that agents may work on this issue. A factory that adds the label itself could start an issue that nobody has finished preparing.

An issue without the label still does not start, and the factory shows that its label is missing. The first reviewer agreed, on two conditions that this revision meets: the complete list of ready issues above, and the rollback note under "Upgrade". **This change needs the Director's agreement.**

### The existing marks

- **"Waiting for"** also takes a *stopped* item out of the attention list, and a Leader can set it without write access to GitHub. It stays for stopped items. For an item that has not started, a new mark is refused and the answer explains how to add the link; existing marks keep working.
- **"Split"** stays for a stopped item that someone split by hand, and counts as a split in rule 1.

## 3. Splitting an issue

### Proposal

- The Leader proposes a split for an item that has stopped or has not started. An item being worked on must stop first.
- It has 2 to 10 parts. Each has a title, a text, a lane label, an optional difficulty, and the earlier parts it waits for.
- It is refused if a part is empty, if the order has a cycle, or if the item already has an open proposal or an applied split.
- The texts are made safe when they are proposed: mentions become inert, and text that looks like a secret is refused. The check allows commit ids. What people approve is exactly what is published.
- The proposal is stored as a mark on the item, like the marks above, so that a comment on the issue cannot restart it. The item is held until the proposal is decided or withdrawn.

### Approval

- The team's Supervisor or a Director sees the exact texts, labels and order, and what waits for the original. They approve or decline with a reason. A Leader cannot approve.
- Approval is for that version: the proposal, the attempt, and the issue's milestone, labels and links. If one changed, it is refused and shown again. A new comment does not matter.
- Before it accepts, the factory checks that it can write issues, that the milestone is open and that the labels exist.

### Applying it

The repository's poll applies an approved split, one step at a time, and continues after a restart. While the team is paused or autonomy is off, it waits and says so.

1. **Create** each part in the original's milestone, with a link back to the original, its own lane and difficulty, and the original's other labels. **No team's ready or design label is copied.**
2. **Link** the parts in the approved order.
3. **Read back** the parts and links, and compare them with the approval.
4. **Switch over,** in one transaction: record the split and end the original's work item with a new outcome, "split", that needs no pull request.
5. **Label:** add the ready label to the parts, if the original had it, and remove it from the original.

- **No part can start before step 5,** so none can start without its links. The factory also refuses to admit a part before step 4, whatever its labels.
- **The original's own blockers** are not copied. The factory holds a part while its original has an undone blocker. This also works for a blocker in another repository or one it cannot read.
- **Nothing is lost if it fails.** Until step 4 the original is only held. The attention list names the step that fails. The Supervisor or a Director can cancel, which closes the created parts as not planned and releases the original.
- **Nothing is created twice.** After a request with an unknown result, the factory looks for the part's hidden marker. It tries again only when a complete list of the issues created since then, read at least two minutes later, does not contain it.

**Afterwards:** the original stays open while its parts are worked on, and cannot be dispatched again. When all are done, the factory closes it as completed.

**If a part is closed as not planned,** what waited for the original stays held and says why. Someone links it to the remaining parts instead, and closes the original.

### Narrowing, and a split made by hand

- A later issue may need only one part. The Leader proposes it to the Supervisor or a Director, who changes the link on GitHub. The factory does not guess.
- The factory cannot recognise a split that someone makes on GitHub. The original is still open, so what waits for it stays held until someone links it to the parts.

## 4. The chain view

- A **Chain** view beside the table on the Work page, for one campaign in one repository; a team with several chooses one. Without a campaign it says that there is none. The controller computes it and the web app draws it, so the clients can use the same data later.
- **Left to right:** a column is the longest path to that issue. Lanes are the team's lane labels, and one lane is used when there are none.
- **States:** delivered, under way (with the owner), ready, blocked, label missing, needs attention. Each has text or a symbol as well as colour.
- **Split:** the parts take the original's place, each in its own lane. They carry a common tag with the original's number and "2 of 3 parts merged".
- **Outside blockers** that are not done appear as small stations at the left, with a link.
- **The longest remaining chain** is the path with the most undelivered campaign issues. It is drawn as a thick line and as a strip above the graph, with its length. Where two are equal, the lowest issue numbers win, so that the picture is stable. It counts issues, not time, and says so.
- **Problems** (a cycle, an unknown or cancelled blocker, links not read) have their own place at the top. Issues in a cycle, and those behind them, are listed there and not placed in a column, and are never left out.
- **Selecting a station** marks everything before and after it and shows what it waits for and what waits for it. It works with the keyboard.
- Delivered issues can be folded. On a phone, the graph scrolls sideways and the strip stays in place. It must be readable with 60 issues at 390 px and 1440 px, in both themes.
- No graph library is needed: columns and lanes give every position.

**Every reason is also shown without the graph,** in the Work table, on the item page and, where someone must act, in the attention list: "Waiting for #123", a cycle, an unknown or cancelled blocker, a missing label. So the graph can move out of v4.7 without hiding anything.

## Who may do what

| Action | Who |
|---|---|
| Add or remove a link | Anyone GitHub allows; the factory only adds links when it applies a split |
| Propose or withdraw a split | The team's Leader |
| Approve, decline or cancel a split | The team's Supervisor (launched by the factory or external) or one of its Directors |
| See the chain | Anyone who can see the team's work |

Whoever can edit links on the repository can hold or release work. They can already do that with labels.

## Upgrade

- No setting changes. The first poll after the upgrade reads the links and the count.
- Links that had no effect before now hold work. A check before the upgrade reads the links with the factory's own credential, for each repository. It lists the items they would hold, and fails if the reading fails.
- **Going back to an older version:** pause dispatch first. An older controller ignores links and would start every labelled issue at once.
- The two clients keep working: existing fields keep their meaning and new ones are optional.

## Tests

- **Count:** each cause of "unknown", a restart, a changed selector, a missing milestone, an old reading, autonomy off, one of two repositories unread, a split before and after the next reading.
- **Done rules:** one test for each rule and each order of rules; work merged into another branch, before and after it reaches the waiting branch; a blocker on another team, in another repository and unreadable; a stopped, deferred and retried item.
- **Holding:** a link removed or added between the choice and the start; links unreadable while an item without links starts; more than 100 ready issues; cycles; a held item in front of a free one.
- **Split:** a crash after every step; a permanent failure and a cancel at each step before the switch; a repeated approval; a changed proposal; a comment during the proposal; another team's ready label on the original; a part never ready without its links; nested splits.
- **Chain:** depth, longest chain and problems on fixtures, and the browser tests above.
- **One end-to-end trial** on an isolated instance with a test repository: a chain of four issues, one split in the middle, and no manual step after the start.

## Building order

1. Store and show the count (#2621).
2. Read the complete ready list and the links, and hold work.
3. Splits: proposal and approval, then applying.
4. The chain view.

Steps 1 and 2 are useful on their own.

## Not in this design

Time estimates, dispatch order by longest chain, links between factories beyond the closing rule, automatic narrowing, stopping work that has started, and editing links in the web app.
