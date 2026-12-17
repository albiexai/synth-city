package tui

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// fakeGitHub counts what the panes ask for, and answers without a network.
type fakeGitHub struct {
	issues   []int64
	comments []int
	pulls    []int64
	err      error
	pullErr  error
	pullData githubissue.PullFiles // what PullFiles returns; when empty, one small file
	hasNext  bool
}

func (f *fakeGitHub) PullFiles(_ context.Context, _, _ string, pr int64) (githubissue.PullFiles, error) {
	f.pulls = append(f.pulls, pr)
	if f.pullErr != nil {
		return githubissue.PullFiles{}, f.pullErr
	}
	if len(f.pullData.Files) > 0 {
		return f.pullData, nil
	}
	file := githubissue.PullFile{Path: fmt.Sprintf("src/pr%d.go", pr), Status: "modified", Additions: 2, Deletions: 1, HasPatch: true, Patch: "@@ -1,2 +1,3 @@\n context\n-removed\n+added\n+added too"}
	return githubissue.PullFiles{Files: []githubissue.PullFile{file}, Total: 1, TotalAdditions: 2, TotalDeletions: 1}, nil
}

func (f *fakeGitHub) Issue(_ context.Context, _, _ string, n int64) (githubissue.Issue, error) {
	f.issues = append(f.issues, n)
	if f.err != nil {
		return githubissue.Issue{}, f.err
	}
	return githubissue.Issue{Title: fmt.Sprintf("Title of issue %d", n), Body: fmt.Sprintf("Body of issue %d", n), State: "open", CommentCount: 2}, nil
}

func (f *fakeGitHub) Comments(_ context.Context, _, _ string, n int64, page int) (githubissue.CommentPage, error) {
	f.comments = append(f.comments, page)
	c := githubissue.Comment{Author: "reviewer", CreatedAt: epoch, Body: fmt.Sprintf("Comment %d on issue %d", page, n)}
	return githubissue.CommentPage{Comments: []githubissue.Comment{c}, HasNext: f.hasNext}, nil
}

type testClock struct{ t time.Time }

func (c *testClock) now() time.Time { return c.t }

// issueBoard is a board of n items that each have a GitHub issue (work #100+i is issue #i),
// with the Issue pane open on the first one and no read started.
func issueBoard(t *testing.T, n int) (*model, *fakeGitHub, *testClock) {
	t.Helper()
	m, gh, clk := plainBoard(t, n)
	m.key("i", epoch)
	return m, gh, clk
}

// plainBoard is issueBoard with no pane open.
func plainBoard(t *testing.T, n int) (*model, *fakeGitHub, *testClock) {
	t.Helper()
	m, _ := testModel(t, 0)
	gh, clk := &fakeGitHub{}, &testClock{t: epoch}
	m.github, m.clock = gh, clk.now
	m.width, m.height = 160, 40
	var items []factory.Work
	for i := 1; i <= n; i++ {
		items = append(items, factory.Work{ID: int64(100 + i), IssueNumber: int64(i), PR: int64(200 + i), GitHubOwner: "o", GitHubRepo: "r", Title: fmt.Sprintf("Item %d", i), Category: "active"})
	}
	sendPage(m, epoch, items...)
	return m, gh, clk
}

// settle delivers the settle for the current selection and then the read it starts.
func settle(m *model) {
	if cmd := m.settled(settleMsg{m.ticket}); cmd != nil {
		m.receiveIssue(cmd().(issueResult))
	}
}

func TestHoldingDownFetchesOnlyWhereYouStop(t *testing.T) {
	m, gh, _ := issueBoard(t, 12)
	first := m.ticket
	for range 10 {
		m.key("down", epoch)
	}
	if cmd := m.settled(settleMsg{first}); cmd != nil || len(gh.issues) != 0 {
		t.Fatal("a settle for an item that the selection left started a read")
	}
	settle(m)
	if len(gh.issues) != 1 || gh.issues[0] != 11 {
		t.Fatalf("reads after holding ↓: %v, want only issue 11", gh.issues)
	}
}

func TestStalePaneSaysReading(t *testing.T) {
	m, _, _ := issueBoard(t, 3)
	settle(m)
	if v := m.view(); !strings.Contains(v, "Body of issue 1") {
		t.Fatalf("the first item's issue is not shown:\n%s", v)
	}
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "Reading issue #2…") || strings.Contains(v, "of issue 1") {
		t.Fatalf("the pane shows the old item, or does not say it is reading:\n%s", v)
	}
}

func TestRevisitShowsCacheImmediately(t *testing.T) {
	m, gh, clk := issueBoard(t, 3)
	settle(m)
	m.key("down", epoch)
	settle(m)
	m.key("up", epoch)
	if v := m.view(); !strings.Contains(v, "Body of issue 1") || len(gh.issues) != 2 {
		t.Fatalf("a revisit did not show the cache at once, or read again (%v):\n%s", gh.issues, v)
	}
	settle(m) // a fresh entry needs no read, so the settle starts nothing
	if v := m.view(); len(gh.issues) != 2 || strings.Contains(v, "refreshing") || !strings.Contains(v, "Body of issue 1") {
		t.Fatalf("a revisit inside the lifetime read again, or says refreshing (%v):\n%s", gh.issues, v)
	}
	clk.t = clk.t.Add(ghTTL + time.Second)
	m.key("down", epoch)
	m.key("up", epoch)
	if v := m.view(); !strings.Contains(v, "Issue #1 · refreshing") || !strings.Contains(v, "Body of issue 1") {
		t.Fatalf("an old cache entry is not shown as refreshing:\n%s", v)
	}
	settle(m)
	if v := m.view(); strings.Contains(v, "refreshing") || len(gh.issues) != 3 {
		t.Fatalf("the refresh did not run once (%v):\n%s", gh.issues, v)
	}
}

func TestLateResultForOldItemIsDropped(t *testing.T) {
	m, _, _ := issueBoard(t, 3)
	late := m.settled(settleMsg{m.ticket})()
	m.key("down", epoch)
	m.receiveIssue(late.(issueResult))
	if v := m.view(); strings.Contains(v, "of issue 1") {
		t.Fatalf("a late result replaced the current item:\n%s", v)
	}
	if _, kept := m.cache.issues[101]; kept {
		t.Fatal("a dropped result was cached")
	}
}

func TestRateLimitedPaneDoesNotRetry(t *testing.T) {
	m, gh, _ := issueBoard(t, 3)
	gh.err = githubissue.ErrRateLimited
	settle(m)
	if v := m.view(); !strings.Contains(v, "rate limit") {
		t.Fatalf("the rate limit is not shown:\n%s", v)
	}
	m.key("down", epoch)
	if m.selected.work.ID != 102 {
		t.Fatal("the list did not move")
	}
	m.key("up", epoch)
	settle(m)
	if len(gh.issues) != 1 {
		t.Fatalf("the pane read again inside the cache lifetime: %v", gh.issues)
	}
	gh.err = nil
	m.key("tab", epoch) // Issue is the only pane open, so it gets focus
	m.receiveIssue(m.key("r", epoch)().(issueResult))
	if v := m.view(); len(gh.issues) != 2 || !strings.Contains(v, "Body of issue 1") {
		t.Fatalf("r did not read again (%v):\n%s", gh.issues, v)
	}
}

func TestIssuePaneWithoutRefMakesNoRequest(t *testing.T) {
	m, gh, _ := issueBoard(t, 1)
	sendPage(m, epoch, factory.Work{ID: 5, Category: "active"})
	m.key("down", epoch)
	m.key("up", epoch)
	settle(m)
	if v := m.view(); !strings.Contains(v, "No GitHub issue for this item") || len(gh.issues) != 0 {
		t.Fatalf("an item without an issue read GitHub (%v):\n%s", gh.issues, v)
	}
}

func TestFreezePausesPaneFetches(t *testing.T) {
	m, gh, _ := issueBoard(t, 3)
	m.key(" ", epoch)
	m.key("down", epoch)
	settle(m)
	if len(gh.issues) != 0 {
		t.Fatalf("a frozen board read GitHub: %v", gh.issues)
	}
	started := false
	for _, c := range m.key(" ", epoch)().(tea.BatchMsg) { // Space unfreezes: the commands include the held settle
		if c != nil {
			_, ok := c().(settleMsg)
			started = started || ok
		}
	}
	if !started {
		t.Fatal("unfreezing did not start the held read again")
	}
	settle(m)
	if len(gh.issues) != 1 || gh.issues[0] != 2 {
		t.Fatalf("the held read did not run once: %v", gh.issues)
	}
}

func TestWatchWorkKeepsFullScreenIssue(t *testing.T) {
	m, s := testModel(t, 91)
	gh := &fakeGitHub{}
	m.github = gh
	m.width, m.height = 100, 20
	s.detail = factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index", Category: "active"}
	m.apply(m.begin()().(result), epoch)
	cmd := m.key("i", epoch)
	if m.issue == nil || m.panes.open[paneIssue] || cmd == nil {
		t.Fatal("i in follow mode did not open the full-screen reader")
	}
	m.receiveIssue(cmd().(issueResult))
	if v := m.view(); !strings.Contains(v, "Body of issue 720") || len(gh.issues) != 1 {
		t.Fatalf("the full-screen reader did not read through the reader:\n%s", v)
	}
}

func TestIssuePaneKeysScrollAndShowComments(t *testing.T) {
	m, gh, _ := issueBoard(t, 2)
	gh.hasNext = true
	m.key("tab", epoch)
	settle(m)
	m.receiveIssue(issueResult{m.ipane, githubissue.Issue{Title: "Long", Body: strings.Repeat("Paragraph.\n\n", 40) + "Tail.", CommentCount: 2}, nil})
	m.key(" ", epoch)
	if m.frozen || m.ipane.description.offset == 0 {
		t.Fatal("Space froze the board, or did not page the issue")
	}
	m.key("end", epoch)
	if v := m.view(); !strings.Contains(v, "Tail.") {
		t.Fatalf("End did not show the end of the issue:\n%s", v)
	}
	m.receiveComments(m.key("c", epoch)().(commentResult))
	if v := m.view(); !strings.Contains(v, "Comments · page 1  ] next") || !strings.Contains(v, "Comment 1 on issue 1") || !strings.Contains(v, "c description") {
		t.Fatalf("c did not show the comments:\n%s", v)
	}
	m.receiveComments(m.key("]", epoch)().(commentResult))
	if v := m.view(); !strings.Contains(v, "Comments · page 2  [ prev") || len(gh.comments) != 2 {
		t.Fatalf("] did not show the next page of comments (%v):\n%s", gh.comments, v)
	}
}

func TestPaneReadingGolden(t *testing.T) {
	m, _, _ := issueBoard(t, 3)
	m.key("tab", epoch)
	settle(m)
	body := "## Context\n\nThe pane shows the issue for the selected item.\n\n- It follows the selection\n- It keeps what it read for five minutes\n\n```text\n    indented example\n```"
	m.receiveIssue(issueResult{m.ipane, githubissue.Issue{Title: "Show the issue beside the list", Body: body, State: "open", CommentCount: 2}, nil})
	assertGolden(t, "board_pane_reading", render(m.screen(epoch)))
}

func TestPageChangeResetsPaneScroll(t *testing.T) {
	m := paneBoard(t, 80, 24, int(paneDetails), paneDetails)
	m.key("end", epoch)
	if m.paneScroll[paneDetails] == 0 {
		t.Fatal("End did not scroll")
	}
	m.changePage("next", sample{})
	if m.paneScroll[paneDetails] != 0 {
		t.Fatal("a new page kept the old scroll position")
	}
}

func TestScrollClampsStoredPositionWhenContentShrinks(t *testing.T) {
	m := paneBoard(t, 80, 24, int(paneDetails), paneDetails)
	limit, _ := m.detailsLimit(epoch)
	m.paneScroll[paneDetails] = limit + 30 // the content was longer when this was stored
	m.key("up", epoch)
	if got := m.paneScroll[paneDetails]; got != limit-1 {
		t.Fatalf("the first ↑ went to %d, want %d", got, limit-1)
	}
}

func TestEscAfterListFullScreenJumpReturnsToList(t *testing.T) {
	m := paneBoard(t, 160, 40, focusList, paneDetails)
	m.key("f", epoch)
	off := row(9, "attention")
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	m.key("tab", epoch) // focus Details, which the jump opened beside the list
	m.key("esc", epoch)
	if m.panes.focus != focusList || !m.panes.full || m.selected.work.ID != 11 {
		t.Fatalf("Esc did not return to the list in full screen (focus %d, full %v, selected %d)", m.panes.focus, m.panes.full, m.selected.work.ID)
	}
	m.key("esc", epoch)
	if m.panes.full || m.panes.focus != focusList {
		t.Fatal("a second Esc did not leave full screen")
	}
}

func TestFooterOffersIssueKeysOnlyWithAnIssue(t *testing.T) {
	m, _, _ := issueBoard(t, 2)
	m.key("tab", epoch)
	if v := m.view(); !strings.Contains(v, "c comments") || !strings.Contains(v, "r reload") || strings.Contains(v, "r refresh") {
		t.Fatalf("a focused Issue pane does not offer its keys:\n%s", v)
	}
	m.selected.work = factory.Work{ID: 5, Category: "active"} // an item with no GitHub issue
	m.followIssue()
	if v := m.view(); strings.Contains(v, "c comments") || strings.Contains(v, "r reload") || !strings.Contains(v, "r refresh") {
		t.Fatalf("an Issue pane with no issue offers keys that do nothing:\n%s", v)
	}
}

func TestPinnedItemFromNeedsYouShowsItsIssueAfterTheRead(t *testing.T) {
	m, gh, _ := issueBoard(t, 3)
	m.key("d", epoch) // a pinned item needs the Details pane
	m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 500, Title: "Needs a decision"}}}}
	m.key("enter", epoch)
	if v := m.view(); strings.Contains(v, "No GitHub issue for this item") || !strings.Contains(v, "details are not read yet") {
		t.Fatalf("an item that is not read yet is said to have no issue:\n%s", v)
	}
	read := factory.Work{ID: 500, IssueNumber: 77, GitHubOwner: "o", GitHubRepo: "r", Category: "attention"}
	m.Update(result{resource: item, ticket: m.reads[item].ticket, work: read})
	if v := m.view(); !strings.Contains(v, "Reading issue #77…") {
		t.Fatalf("the pane did not follow the item's read:\n%s", v)
	}
	settle(m)
	if v := m.view(); !strings.Contains(v, "Title of issue 77") || len(gh.issues) != 1 || gh.issues[0] != 77 {
		t.Fatalf("the pinned item's issue is not shown (%v):\n%s", gh.issues, v)
	}
}

func TestPaneFollowsAChangedReference(t *testing.T) {
	m, _, _ := issueBoard(t, 2)
	m.start(board)
	changed := factory.Work{ID: 101, IssueNumber: 55, GitHubOwner: "o", GitHubRepo: "r", Category: "active"}
	m.Update(result{resource: board, ticket: m.reads[board].ticket, page: page(changed)})
	if m.ipane == nil || m.ipane.work.IssueNumber != 55 {
		t.Fatal("the pane did not follow the item's new GitHub reference after a board read")
	}
}

func TestEscClosesTheFocusedIssuePane(t *testing.T) {
	m, _, _ := issueBoard(t, 2)
	m.key("esc", epoch)
	if m.panes.open[paneIssue] || m.ipane != nil {
		t.Fatal("Esc did not close the Issue pane")
	}
	m.key("d", epoch)
	m.key("i", epoch)
	m.key("tab", epoch)
	m.key("tab", epoch) // Details, then the Issue pane
	m.key("esc", epoch)
	if m.panes.open[paneIssue] || !m.panes.open[paneDetails] || m.panes.focus != focusList {
		t.Fatal("Esc did not close the pane that had focus, or it closed Details too, or focus did not go to the list")
	}
}

func TestReloadForgetsTheCache(t *testing.T) {
	m, gh, _ := issueBoard(t, 2)
	settle(m)
	m.key("tab", epoch)
	gh.err = errors.New("GitHub issue request failed (HTTP 502)")
	m.receiveIssue(m.key("r", epoch)().(issueResult))
	m.key("shift+down", epoch)
	m.key("shift+up", epoch)
	if v := m.view(); strings.Contains(v, "Body of issue 1") || !strings.Contains(v, "Reading issue #1…") {
		t.Fatalf("a reload that failed left the old text in the cache:\n%s", v)
	}
}

func TestIssuePaneEmptyBodyFailureAndNarrowWidth(t *testing.T) {
	m, gh, _ := issueBoard(t, 2)
	m.key("tab", epoch)
	settle(m)
	m.receiveIssue(issueResult{m.ipane, githubissue.Issue{Title: "Title"}, nil})
	if v := m.view(); !strings.Contains(v, "No issue description.") {
		t.Fatalf("an empty issue is not said to be empty:\n%s", v)
	}
	gh.err = errors.New("Access unavailable")
	m.receiveIssue(m.key("r", epoch)().(issueResult))
	if v := m.view(); !strings.Contains(v, "Access unavailable") {
		t.Fatalf("a failed read shows as empty:\n%s", v)
	}
	m.width = 40
	for _, line := range strings.Split(m.view(), "\n") {
		if lipgloss.Width(line) > 40 {
			t.Fatalf("a line is wider than the terminal: %q", line)
		}
	}
}

func TestOpeningAPaneShowsIt(t *testing.T) {
	title := map[string]string{"Details": "Details · work #101", "Issue": "Reading issue #1…"}
	for _, tc := range []struct {
		name          string
		width, height int
		keys          []string
		want          string
	}{
		{"forced full screen, Issue then Details", 80, 18, []string{"i", "enter"}, "Details"},
		{"tab strip, Issue then Details", 80, 24, []string{"i", "d"}, "Details"},
		{"tab strip, Details then Issue", 80, 24, []string{"d", "i"}, "Issue"},
		{"list full screen, then Details", 160, 45, []string{"i", "f", "enter"}, "Details"},
		{"list full screen, then Issue", 160, 45, []string{"d", "f", "i"}, "Issue"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, _, _ := plainBoard(t, 3)
			m.width, m.height = tc.width, tc.height
			for _, k := range tc.keys {
				m.key(k, epoch)
			}
			if v := m.view(); !strings.Contains(v, title[tc.want]) {
				t.Fatalf("the pane that was opened last is not on screen, want %q:\n%s", title[tc.want], v)
			}
		})
	}
}

func TestJumpWithAFailedReadShowsTheFailure(t *testing.T) {
	m, _, _ := issueBoard(t, 3)
	m.width, m.height = 80, 24 // one pane fits: the jump opens Details, not the Issue pane that was shown
	m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 500, Title: "Needs a decision"}}}}
	m.key("enter", epoch)
	m.Update(result{resource: item, ticket: m.reads[item].ticket, err: errors.New("read refused")})
	if v := m.view(); !strings.Contains(v, "Details unavailable · read refused") {
		t.Fatalf("the failed read is out of sight:\n%s", v)
	}
}

func TestIssuePaneSaysThereIsMoreText(t *testing.T) {
	m, _, _ := issueBoard(t, 2)
	m.height = 24
	m.key("tab", epoch)
	settle(m)
	m.receiveIssue(issueResult{m.ipane, githubissue.Issue{Title: "Long", Body: strings.Repeat("Paragraph.\n\n", 40) + "Tail.", State: "open"}, nil})
	if v := m.view(); !strings.Contains(v, "▼ more below") || strings.Contains(v, "▲") {
		t.Fatalf("a cut-off issue has no marker below:\n%s", v)
	}
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "▲▼ more above and below") {
		t.Fatalf("a scrolled issue does not say there is more both ways:\n%s", v)
	}
	m.key("end", epoch)
	at := m.ipane.description.offset
	v := m.view()
	if m.ipane.description.offset != at {
		t.Fatalf("drawing the pane moved the scroll position from %d to %d", at, m.ipane.description.offset)
	}
	if !strings.Contains(v, "▲ more above") || strings.Contains(v, "▼") || !strings.Contains(v, "Tail.") {
		t.Fatalf("the end of the issue shows no end marker, or not its last line:\n%s", v)
	}
}

func TestOpeningFromAnotherPaneShowsTheNewPane(t *testing.T) {
	for _, tc := range []struct {
		name          string
		width, height int
		focus         paneKind
		key, want     string
		full          bool
	}{
		{"tab strip, Issue focused, d", 80, 24, paneIssue, "d", "Details · work #101", false},
		{"tab strip, Details focused, i", 80, 24, paneDetails, "i", "Reading issue #1…", false},
		{"forced full screen, Issue focused, d", 160, 18, paneIssue, "d", "Details · work #101", false},
		{"forced full screen, Details focused, i", 80, 18, paneDetails, "i", "Reading issue #1…", false},
		{"both fit, Issue focused, d", 160, 45, paneIssue, "d", "Details · work #101", false},
		{"full screen Issue, d", 160, 45, paneIssue, "d", "Details · work #101", true},
		{"full screen Details, i", 160, 45, paneDetails, "i", "Reading issue #1…", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, _, _ := plainBoard(t, 3)
			m.width, m.height = tc.width, tc.height
			other := map[paneKind]string{paneDetails: "d", paneIssue: "i"}[tc.focus]
			m.key(other, epoch)
			m.panes.focus, m.panes.full = int(tc.focus), tc.full
			m.key(tc.key, epoch)
			if v := m.view(); !strings.Contains(v, tc.want) || m.panes.focus == int(tc.focus) {
				t.Fatalf("the pane that was opened is not on screen, or has no focus (focus %d):\n%s", m.panes.focus, v)
			}
		})
	}
	m, _, _ := plainBoard(t, 3)
	m.key("d", epoch)
	m.key("i", epoch)
	if m.panes.focus != focusList {
		t.Fatal("opening a pane from the list moved focus")
	}
}

// paneStates calls fn for every combination of open panes, focus, full screen and
// terminal size, on a fresh board that has those panes open.
func paneStates(t *testing.T, fn func(name string, m *model, open []paneKind, focus int, full bool, height int)) {
	t.Helper()
	kinds := []paneKind{paneDetails, paneIssue, panePR, paneAgent}
	keyOf := map[paneKind]string{paneDetails: "d", paneIssue: "i", panePR: "D", paneAgent: "L"}
	for _, size := range [][2]int{{80, 18}, {80, 24}, {80, 45}, {160, 18}, {160, 24}, {160, 45}} {
		for mask := range 1 << len(kinds) { // which panes are open
			var open []paneKind
			foci := []int{focusList}
			for i, k := range kinds {
				if mask&(1<<i) != 0 {
					open = append(open, k)
					foci = append(foci, int(k))
				}
			}
			for _, focus := range foci {
				for _, full := range []bool{false, true} {
					if full && len(open) == 0 {
						continue
					}
					m, _, _ := plainBoard(t, 3)
					m.width, m.height = size[0], size[1]
					for _, k := range open {
						m.key(keyOf[k], epoch)
					}
					m.panes.focus, m.panes.full = focus, full
					fn(fmt.Sprintf("%dx%d open %v focus %d full %v", size[0], size[1], open, focus, full), m, open, focus, full, size[1])
				}
			}
		}
	}
}

// boxed says a pane's box, with this title on its top edge, is drawn. The title alone may be
// only a name in the tab strip, which lists every open pane.
func boxed(view, title string) bool {
	return strings.Contains(view, "╭ "+title) || strings.Contains(view, "┏ ▶ "+title)
}

// TestOpeningAndClosingSweep presses d, Enter and i in every state. The pane that was
// opened must be drawn, and must have focus when it was opened from another pane. A pane
// that was closed leaves the previous open pane, or the list, drawn.
func TestOpeningAndClosingSweep(t *testing.T) {
	titles := map[paneKind]string{paneDetails: "Details · work #101", paneIssue: "Reading issue #1…", panePR: "Reading PR #201…", paneAgent: "Agent"}
	for key, target := range map[string]paneKind{"d": paneDetails, "enter": paneDetails, "i": paneIssue, "D": panePR, "L": paneAgent} {
		paneStates(t, func(name string, m *model, open []paneKind, focus int, full bool, height int) {
			name += " key " + key
			m.key(key, epoch)
			v := m.view()
			if slices.Contains(open, target) { // the key closed it
				var rest []paneKind
				for _, k := range open {
					if k != target {
						rest = append(rest, k)
					}
				}
				listFull := full && focus == focusList && height >= 20 // made full screen on purpose; under 20 rows a pane has the screen
				drawn := false                                         // with more than one pane left and room for one, the layout picks which
				for _, k := range rest {
					drawn = drawn || boxed(v, titles[k])
				}
				if len(rest) > 0 && !listFull && !drawn {
					t.Fatalf("%s: the pane left open is not drawn:\n%s", name, v)
				}
				if (len(rest) == 0 || listFull) && !strings.Contains(v, "All work") {
					t.Fatalf("%s: the list is not drawn:\n%s", name, v)
				}
				if f := m.panes.focus; f != focusList && !m.panes.open[f] {
					t.Fatalf("%s: focus is on a closed pane", name)
				}
				if focus == int(target) && (m.panes.focus != focusList || m.panes.full) { // the focused pane closed
					t.Fatalf("%s: closing the focused pane left focus %d, full %v; want the list, not full screen", name, m.panes.focus, m.panes.full)
				}
				return
			}
			if !boxed(v, titles[target]) {
				t.Fatalf("%s: the pane that was opened is not drawn:\n%s", name, v)
			}
			if want := map[bool]int{true: focusList, false: int(target)}[focus == focusList]; m.panes.focus != want {
				t.Fatalf("%s: focus is %d, want %d", name, m.panes.focus, want)
			}
		})
	}
}

// TestJumpSweep makes each jump (a, Needs you, find) in every state. Details must be
// drawn, and must have focus when a pane had focus.
func TestJumpSweep(t *testing.T) {
	for _, via := range []string{"a", "needs you", "find"} {
		paneStates(t, func(name string, m *model, open []paneKind, focus int, full bool, height int) {
			name += " via " + via
			off := factory.Work{ID: 500, IssueNumber: 77, GitHubOwner: "o", GitHubRepo: "r", Category: "attention"}
			switch via {
			case "a":
				m.attention = sample{off, epoch}
				m.key("a", epoch)
			case "needs you":
				m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 500, Title: "Needs a decision"}}}}
				m.key("enter", epoch)
			case "find":
				m.jumpFromPanel(sample{off, epoch}, epoch)
				m.followIssue()
			}
			if v := m.view(); !strings.Contains(v, "Details · work #500") {
				t.Fatalf("%s: Details is not drawn after the jump:\n%s", name, v)
			}
			if want := map[bool]int{true: focusList, false: int(paneDetails)}[focus == focusList]; m.panes.focus != want {
				t.Fatalf("%s: focus is %d, want %d", name, m.panes.focus, want)
			}
		})
	}
}

// Two Esc keys close two panes, one at a time: the pane that has focus, then the other one.
func TestTwoEscClosePanesOneAtATime(t *testing.T) {
	for _, full := range []bool{false, true} {
		m, _, _ := plainBoard(t, 3)
		m.key("d", epoch)
		m.key("i", epoch)
		m.key("tab", epoch)
		m.key("tab", epoch) // Details, then the Issue pane
		m.panes.full = full
		if full {
			m.key("esc", epoch) // the first Esc leaves full screen
			if m.panes.full || !m.panes.open[paneIssue] || m.panes.focus != int(paneIssue) {
				t.Fatalf("full %v: Esc did not only leave full screen", full)
			}
		}
		m.key("esc", epoch)
		if m.panes.open[paneIssue] || !m.panes.open[paneDetails] || m.panes.focus != focusList || m.panes.full {
			t.Fatalf("full %v: the first Esc left Issue %v, Details %v, focus %d", full, m.panes.open[paneIssue], m.panes.open[paneDetails], m.panes.focus)
		}
		m.key("esc", epoch)
		if len(m.panes.visible()) != 0 || m.panes.focus != focusList {
			t.Fatalf("full %v: the second Esc left panes open: %v", full, m.panes.visible())
		}
	}
}
