package tui

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// fakeGitHub counts what the panes ask for, and answers without a network.
type fakeGitHub struct {
	issues   []int64
	comments []int
	err      error
	hasNext  bool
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
	m, _ := testModel(t, 0)
	gh, clk := &fakeGitHub{}, &testClock{t: epoch}
	m.github, m.clock = gh, clk.now
	m.width, m.height = 160, 40
	var items []factory.Work
	for i := 1; i <= n; i++ {
		items = append(items, factory.Work{ID: int64(100 + i), IssueNumber: int64(i), GitHubOwner: "o", GitHubRepo: "r", Title: fmt.Sprintf("Item %d", i), Category: "active"})
	}
	sendPage(m, epoch, items...)
	m.key("i", epoch)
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
	m.key(" ", epoch)
	if m.resumeIssue() == nil {
		t.Fatal("unfreezing did not start the read again")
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
