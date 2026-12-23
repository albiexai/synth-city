# Dependencies, splits and an exact campaign count (v4.7)

Status: **approved by the Director on 2026-12-23** (revision 3), after two independent reviews, one after the other. An implementation plan follows, with its own review. **Splits in one action are for v4.8;** everything else is for v4.7. It covers #2142 (dependencies and the chain view), #1287 (splits) and #2621 (the exact count).

## Intent

A Director looks at the factory and sees how much of the campaign is left, what is waiting for what, and which chain of work decides when it ends. The factory, not a person with a list, holds work back until what it needs has been delivered, and keeps doing so when an issue is split halfway.

Success means:

- In a campaign with a milestone or label, the Overview never says "backlog unknown" after the first successful reading.
- Nobody marks an issue ready by hand because another one merged.
- No item starts before the work it depends on is in its base branch, including after a split.

It does not estimate time, and it does not choose the order of independent work.

## Decisions (Director, 2026-12-23)

1. Dependencies, the chain view and the count are in v4.7. Splits in one action move to v4.8, because the reviews showed that they are the largest and riskiest part. In v4.7 an issue is split by hand with links.
2. Dependencies come only from GitHub's own "blocked by" links, not from text in an issue.
3. A dependency handled outside the factory counts as done when its issue is closed as completed.
4. For a split, the Leader proposes the parts and their order; the Supervisor or a Director approves in one action; the factory creates the issues and links. What waited for the original waits for all its parts. (v4.8)
5. There is no setting that adds the ready label. Every prepared issue is labelled at the start, and a link holds it until its turn.

## Current state

- **The count** (`agent_team_campaign_service.py`) reads every issue in the campaign's milestone or label at the end of each poll, every 60 seconds by default. The reading is kept in memory and used for three intervals. A restart, an outage or a failing poll makes the total unknown. So does switching off the repository or the team's autonomy, because no poll runs then. In a team with several repositories, one that cannot be read makes the whole total unknown. One delivery record that cannot be matched to an issue also removes the total (`classify_progress`, `uncertain`).
- **Dependencies:** a Leader can mark a pending or stopped item as waiting for one issue number in the same repository (`attention_disposition`, kind `waiting`). `pending_dispatch_allowed()` then holds it until that issue's item is done. It does not read GitHub's links.
- **Leaders keep their own list.** Every Leader is told to collect dependencies from issue text, to treat a closed blocker as satisfied, and to retry stopped items on that basis. The merge notice and a Mail tool repeat it.
- **Splits:** a Leader can record the part numbers on a stopped item (kind `split`). The mark applies only while the item is stopped. The issues are created by hand. The original and its parts are all counted. An unstarted item cannot be ended as superseded, and a stopped one only with a merged pull request.
- **Creating issues:** the design-review follow-up already creates issues safely after a crash: it writes a hidden marker, records the attempt before the request, and afterwards only looks for the marker. It does not repeat a request whose result is unknown.
- **Closing:** after an automatic merge the factory closes the issue as completed, whatever branch the work merged into.
- **Ready issues:** the poll reads at most 100 open issues with the ready label, and reads each waiting item again with its own request.
- **GitHub:** every issue in a REST list carries the number of issues that block it. One GraphQL query returns 100 issues with their "blocked by" links, for 3 of the 5,000 points an hour (measured on this repository). REST adds and removes a link.

## 1. The exact count

- **The last complete reading is stored in the database,** one per repository scope, with the selector it was read for and its time. A reading made for another milestone, label or repository is never used, and an older reading never replaces a newer one.
- **A reading has three outcomes.** *Complete* replaces the stored one. *Failed* keeps it. *Not found* (GitHub answered, and the milestone or label no longer exists) keeps it and names what is missing, because someone must correct the campaign. A label is checked to exist, so that a renamed one is not read as an empty campaign. A campaign above the reading limit (1,000 issues) says so.
- **Display uses the stored reading whatever its age.** After three intervals without a new one, the count shows its time, as the Overview already can: "12 of 40, as of 10:42". The factory's own facts (merged, under way) stay live. A decision never uses a stored reading; finishing a campaign keeps its own live check.
- **One job does this reading,** apart from the dispatch poll, and replaces the readings that the poll and the Work page make today. It runs while a campaign is active or finishing, also when autonomy or the repository is off. Finding the campaign of an upgraded team stays in the poll.
- **One stored reading per repository scope and campaign,** so that a finished campaign keeps its last one.
- **Every issue is counted once, in one group:** done, under way, needs attention, held or queued, not started. The total is their sum, on every page. An issue that left the milestone and came back is counted once, also in new retrospectives; stored ones do not change (Director, 2026-12-23).
- **When the number is not the whole truth, it says so.** A repository never read is named ("12 of 40, without owner/name"). Closed issues that an unmatched delivery may belong to are given as a number beside the total. The rules that retrospectives use for coverage do not change.
- **Before the first reading** the Overview says "Reading the backlog". A team with nothing to select says "No campaign scope set".
- **Splits in one action (v4.8):** parts are not counted until the split is complete. Then they replace the original, in one step.
- **One calculation** serves the Overview card, the team row and the Work page, which no longer fails when GitHub does. The campaign page keeps its snapshots, and a test holds both to the same numbers for the same facts.
- **Clients:** released clients do not know the new notes. For them, `backlog_state` keeps its two values and says "available" only when every repository has been read. The new facts go into new optional fields.

## 2. Dependencies

### Reading them

- **The list of ready issues says which issues have links,** through GitHub's count of all blockers, open and closed (`total_blocked_by`). A missing count means "not read", never "none".
- The links are read for those issues, 100 issues at a time. For each blocker the factory keeps its repository, number, title, state and closing reason, with the time of the reading. An answer with any error is a failed reading. Fewer links than the count means an unknown blocker.
- **The list of ready issues is read completely,** page by page, not only its first 100. It also supplies the labels and milestone of each waiting item, which today takes a request per item.

### When a blocker is done

**A reopened issue is not done,** whatever was delivered (Director, 2026-12-23): not until it is closed as completed again. The factory never closes a reopened issue again by itself. **A cancelled issue is not done either,** even when the factory delivered it before: one closed as not planned or as a duplicate holds what waits for it until someone removes the link (Director, 2026-12-23). For every other issue, the first rule that applies decides:

1. **It was split by this factory (v4.8):** done when all its parts are done, by these same rules, even if someone closed the original.
2. **This factory has an unfinished work item for it, on any team, including a stopped one:** not done, even if the issue is closed.
3. **This factory delivered it with a pull request:** done when the merge is in the code that the waiting item will start from. For a blocker in another repository, the merge itself is enough. If the merge cannot be proven, it is not done and the reason says so. The same holds for a factory pull request whose outcome is not known yet, even when its issue is closed as completed.
4. **It is closed as completed:** done. This is the Director's rule for work outside the factory. It also covers design work and work that a person did by hand.
5. **Anything else:** not done. For an issue closed as not planned or as a duplicate, the reason says that the blocker was cancelled, so that someone removes or replaces the link.

Delivery is taken from the factory's permanent delivery records, not from the work item, which can be deleted with its team. From v4.7 they include the merge commit. For older ones the factory reads the pull request. If the repository was renamed or moved and cannot be matched yet, the blocker is not done and the reason says so.

**The way out is always the same:** remove or replace the link on GitHub.

### Holding work back

- **A link always holds.** An item with an undone blocker is not started, on every team, with no setting. That is what the link means on GitHub.
- **Three checks,** by the same rules:
  1. Each poll decides which waiting items are held and why, and stores that for choosing work and for every page.
  2. Just before an item starts, its own issue is read again: links, labels and milestone.
  3. In the prepared workspace, before the agent gets its brief, the merges of its blockers must be in the code that is checked out. This needs no request to GitHub, and it catches a moved, renamed or replaced branch.
- If the second or third check fails, the item goes back to waiting and gives its builder and workspace back.
- What remains is a link added in the seconds between the second check and the brief. That is treated as added after the start.
- **It fails closed, and only where it must.** An item whose links could not be read is held with the reason "links not read". Items without links are not affected.
- **It is never silent.** Links that stay unreadable become a health finding. GraphQL has its own hourly limit, which the factory now respects for all its GraphQL requests.
- **Cycles,** including those that arise through a split, hold all their issues. The team's attention list names them once.
- **Started means that the agent got its first brief:** the assignment Mail is stored. Without it nothing is launched, and the factory tries again (Director, 2026-12-23). The factory records that moment and keeps it through a retry. If it is uncertain, the item counts as started and is shown for recovery. A started item is never held by a link added later. It shows a warning.
- A held item takes no builder and no place in the dispatch order. The items behind it can start.

### Leaders stop keeping their own list

The instructions to collect dependencies from issue text and to retry items when a blocker closes are removed: from the Leader's charter, the merge notice and the Mail tool. Leaders see the factory's reasons instead. Recovery instructions that are not about dependencies stay.

### Automatic start

The first idea was a setting that adds the ready label to an issue when its blockers are done. Because a link always holds, no setting is needed: **label every prepared issue at the start, and the factory starts each one when its blockers are done.** This saves a setting and a GitHub write. It also keeps the meaning of the label: a person has decided that agents may work on this issue. A factory that adds the label itself could start an issue that nobody has finished preparing.

It needs two things, which are part of this design: the complete list of ready issues, and a quiet way back. **Removing the ready label from an item that has not started withdraws it,** without the alarm that this raises today. It also lets a team change its repository or base branch when only such items were waiting.

### The existing marks

- **"Waiting for"** also takes a *stopped* item out of the attention list, and a Leader can set it without write access to GitHub. It stays for stopped items. For an item that has not started, a new mark is refused and the answer explains how to add the link. Existing marks follow the rules above, like a link, and can now be cleared.
- **"Split"** stays as a note on a stopped item that someone split by hand. It never releases other work, because nobody approved it.

## 3. Splitting an issue

### By hand, on GitHub

This works as soon as section 2 does, with no more code. Someone creates the parts, links the original as "blocked by" each part, and takes the ready label off the original. What waits for the original waits until it is closed, and someone closes it when its parts are done. If its item had stopped, the Leader also ends that item, as today. The original is counted as well as its parts until then.

### In one action (v4.8)

**Proposal**

- The Leader proposes a split for a code item that has stopped or has not started. An item being worked on must stop first.
- It has 2 to 10 parts. Each has a title, a text, a lane (if the team uses lanes), an optional difficulty, and the earlier parts it waits for.
- It is refused if a part is empty, if the order has a cycle, if one of the original's blockers cannot be read, or if the item already has an open proposal or an applied split.
- The texts are made safe when they are proposed: mentions become inert, and text that looks like a secret is refused. The check allows commit ids. What people approve is exactly what is published.

**Its own record.** A proposal is a record of its own that reserves the issue, not a mark on the item, because a retry or a milestone change clears marks. Everything that can restart, retry, move, close or admit the issue checks for it. If the original is moved or closed by a person, the split stops and asks.

**Approval**

- The team's Supervisor or a Director sees the exact texts, labels and order, and what waits for the original. They approve or decline with a reason. A Leader cannot approve.
- Approval is for that version: the proposal, the attempt, the issue's text, milestone, labels and links, and the team's repository and labels. This is checked again before the first part is created and before the switch. If something changed, the split stops and is shown again. A new comment does not matter.
- Authority is checked when the decision is stored, and every decision is audited.

**Applying it.** The repository's poll takes one step at a time and continues after a restart. While the team is paused or autonomy is off, it waits and says so.

1. **Create** each part in the original's milestone, if it has one, with a link back, its own lane and difficulty, and the original's other labels. **No team's ready or design label is copied.**
2. **Link** the parts in the approved order, and link the original's undone blockers to every part.
3. **Read back** the parts, with their labels, milestone and links, and compare them with the approval.
4. **Switch over,** in one transaction: the split is recorded, the original's work item ends with the outcome "split", and the parts replace it in the count.
5. **Label:** add the ready label to each part, if the original still had it, and remove it from the original. The result is recorded for each part and repeated until all are done.

- **No part can start before step 4,** whatever its labels. Each part carries a hidden marker from its creation, and no team admits an issue with the marker of an unfinished split.
- **Nothing is lost if it fails.** Until step 4 the original is only held. The attention list names the step that fails. The Supervisor or a Director can cancel, which closes the created parts as not planned and then releases the original.
- **Nothing is created twice by the factory.** After a request with an unknown result, it looks for the part's marker. If it cannot find it, it does not try again by itself: the Supervisor or a Director says whether the part exists. A cancel waits for this answer too.

**Afterwards** the original stays open while its parts are worked on, and cannot be dispatched again. When all are done, the factory closes it as completed. If a part is closed as not planned, what waited for the original stays held and says why; someone links it to the remaining parts and closes the original.

**Narrowing:** a later issue may need only one part. The Supervisor or a Director changes that link on GitHub. The factory does not guess.

## 4. The chain view

- A **Chain** view beside the table on the Work page, for one campaign in one repository; a team with several chooses one. Without a campaign it says that there is none. The controller computes it and the web app draws it, so the clients can use the same data later.
- **Left to right:** a column is the longest path to that issue. Lanes are the team's lane labels, and one lane is used when there are none. An issue with several lane labels goes in the first one in the team's order. Issues in the same place are stacked by number.
- **States:** delivered, under way (with the owner), ready, blocked, label missing, needs attention. If several apply, the later one in this list is shown and the details give all of them. Each has text or a symbol as well as colour.
- **Split in one action (v4.8):** the parts take the original's place, each in its own lane. They carry a common tag with the original's number and "2 of 3 parts merged".
- **Outside blockers** that are not done appear as small stations at the left, with a link. Someone who may not see that repository in the factory sees only that there is an outside issue.
- **The longest remaining chain** is the path with the most undelivered campaign issues. A delivered issue in between joins its neighbours but is not counted. It is drawn as a thick line and as a strip above the graph, with its length. Where two are equal, the lowest issue numbers win, so that the picture is stable. It counts issues, not time, and says so.
- **Problems** (a cycle, an unknown or cancelled blocker, links not read) have their own place at the top. Issues in a cycle, and those behind them, are listed there and not placed in a column, and are never left out.
- **Selecting a station** marks everything before and after it and shows what it waits for and what waits for it. It works with the keyboard.
- Delivered issues can be folded. On a phone, the graph scrolls sideways and the strip stays in place. It must be readable with 60 issues at 390 px and 1440 px, in both themes.
- No graph library is needed: columns and lanes give every position.

**Every reason is also shown without the graph,** in the Work table and, where someone must act, in the attention list, also for issues that have no work item yet: "Waiting for #123", a cycle, an unknown or cancelled blocker, a missing label. So the graph can move out of v4.7 without hiding anything.

## Who may do what

| Action | Who |
|---|---|
| Add or remove a link | Anyone GitHub allows; the factory only adds links when it applies a split |
| Propose or withdraw a split (v4.8) | The team's Leader |
| Approve, decline or cancel a split (v4.8) | The team's Supervisor (launched by the factory or external) or one of its Directors |
| See the chain | Anyone who can see the team's work |

Whoever can edit links on the repository can hold or release work. They can already do that with labels.

## Upgrade

- No setting changes. The first poll after the upgrade reads the links and the count.
- Links that had no effect before now hold work. A check before the upgrade reads the links with the factory's own credential, for each repository. It lists the items they would hold, and fails if the reading fails.
- **Going back to an older version:** an older controller ignores links and starts every labelled issue when dispatch resumes. A check before going back lists the held items and unfinished splits. The ready label is taken off the held items, and splits are finished or cancelled, before dispatch resumes.
- The two clients keep working: existing fields keep their meaning and new ones are optional.

## Tests

- **Count:** each cause of "unknown", a restart, a changed selector, a missing milestone and a renamed label, an old reading, autonomy off, one of two repositories unread, an issue that left and came back, a reading during a split. The released clients never say that no work is left when a repository is unread.
- **Done rules:** one test for each rule and each order of rules; merge, squash and rebase; work merged into another branch, before and after it reaches the waiting branch; a delivery without a merge commit or whose team was deleted; a blocker on another team, in another repository and unreadable; a stopped, deferred, reopened and retried item.
- **Holding:** a link added or removed, and a label removed, between the choice and the start; a branch moved back after the choice; a prepared workspace older than the branch; links unreadable while an item without links starts; more than 100 ready issues; cycles; a held item in front of a free one.
- **Split in one action (v4.8):** a crash after every step; a permanent failure and a cancel at each step before the switch; a request with an unknown result, then a cancel; a repeated approval; a changed proposal, label or milestone after approval; a retry, a move and a closure of the original during a split; another team's ready label on the original; nested splits.
- **Chain:** columns, longest chain and problems on fixtures, and the browser tests above.
- **One end-to-end trial** on an isolated instance with a test repository: a chain of four issues, all labelled at the start, with one split by hand in the middle and no other manual step.

## Building order

1. Store and show the count (#2621).
2. Read the complete ready list and the links, hold work, and change the Leader's instructions (#2142, first part).
3. The chain view (#2142, second part).
4. In v4.8: splits in one action (#1287).

Each step is useful without the next one.

## Not in this design

Time estimates, dispatch order by longest chain, links between factories beyond the closing rule, automatic narrowing, stopping work that has started, splitting design items, and editing links in the web app.
