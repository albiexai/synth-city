package tui

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

var epoch = time.Unix(1_700_000_000, 0)

type script struct {
	page          factory.Page
	detail        factory.Work
	queries       []factory.Query
	ids           []int64
	teams         []factory.Team
	progress      []factory.CampaignProgress
	progressTeam  int64
	lastCtx       context.Context
	searchMatches []factory.Work
	searchQuery   factory.Query
	searchNumber  int64
	panes         []factory.AgentPane
	panesTeam     int64
	panesCalls    int
	tailCalls     []string
	tailText      string
	tailFor       map[string]string
	tailErr       error
	tailErrFor    map[string]error
	roster        []factory.TeamPreset
	listPages     []factory.CampaignPage
	listQueries   []factory.CampaignQuery
	listErr       error
	health        factory.CampaignHealth
	pace          *factory.CampaignPace
	healthErr     error
	rosterErr     error
	members       []factory.TeamMember
	memberReads   []int64
	summary       factory.TeamSummary
	chains        []factory.Chain
	chainErr      error
}

func (s *script) List(ctx context.Context, q factory.Query) (factory.Page, error) {
	s.queries = append(s.queries, q)
	s.lastCtx = ctx
	return s.page, nil
}
func (s *script) Show(ctx context.Context, id int64) (factory.Detail, error) {
	s.ids = append(s.ids, id)
	s.lastCtx = ctx
	return factory.Detail{Work: s.detail}, nil
}
func (s *script) Teams(context.Context) ([]factory.Team, error) { return s.teams, nil }
func (s *script) CampaignList(ctx context.Context, q factory.CampaignQuery) (factory.CampaignPage, error) {
	s.lastCtx = ctx
	s.listQueries = append(s.listQueries, q)
	if len(s.listPages) == 0 {
		return factory.CampaignPage{}, s.listErr
	}
	page := s.listPages[0]
	s.listPages = s.listPages[1:]
	return page, s.listErr
}
func (s *script) CampaignHealth(ctx context.Context, c factory.Campaign) (factory.CampaignHealth, error) {
	s.lastCtx = ctx
	return s.health, s.healthErr
}
func (s *script) CampaignPace(ctx context.Context, c factory.Campaign) (*factory.CampaignPace, error) {
	s.lastCtx = ctx
	return s.pace, s.healthErr
}
func (s *script) TeamRoster(ctx context.Context) ([]factory.TeamPreset, error) {
	s.lastCtx = ctx
	return s.roster, s.rosterErr
}
func (s *script) TeamMembers(ctx context.Context, team int64) ([]factory.TeamMember, error) {
	s.lastCtx = ctx
	s.memberReads = append(s.memberReads, team)
	return s.members, nil
}
func (s *script) TeamSummary(ctx context.Context, team int64, _ func() time.Time) (factory.TeamSummary, error) {
	s.lastCtx = ctx
	return s.summary, nil
}
func (s *script) Campaigns(ctx context.Context, team int64) ([]factory.CampaignProgress, error) {
	s.progressTeam, s.lastCtx = team, ctx
	return s.progress, nil
}
func (s *script) SearchIssue(ctx context.Context, q factory.Query, n int64) ([]factory.Work, error) {
	s.lastCtx, s.searchQuery, s.searchNumber = ctx, q, n
	return s.searchMatches, nil
}
func (s *script) AgentPanes(ctx context.Context, team int64) ([]factory.AgentPane, error) {
	s.lastCtx, s.panesTeam = ctx, team
	s.panesCalls++
	return s.panes, nil
}

func (s *script) CampaignChains(context.Context, int64) ([]factory.Chain, error) {
	return s.chains, s.chainErr
}

func (s *script) Inbox(context.Context, int64) (factory.Inbox, error)            { return factory.Inbox{}, nil }
func (s *script) PreviewPane(context.Context, factory.AgentPane) (string, error) { return "", nil }

// PreviewPaneTail answers with the text for the pane, else tailText, and counts the calls.
func (s *script) PreviewPaneTail(_ context.Context, pane factory.AgentPane) (string, error) {
	s.tailCalls = append(s.tailCalls, pane.Pane)
	if err, ok := s.tailErrFor[pane.Pane]; ok {
		return "", err
	}
	if s.tailErr != nil {
		return "", s.tailErr
	}
	if text, ok := s.tailFor[pane.Pane]; ok {
		return text, nil
	}
	return s.tailText, nil
}
func (s *script) Supervisor(ctx context.Context, team int64) (factory.SupervisorObservation, error) {
	s.lastCtx = ctx
	return factory.SupervisorObservation{Status: "none"}, nil
}

func row(id int64, cat string) factory.Work {
	return factory.Work{ID: id, Category: cat, Title: "work"}
}
func page(items ...factory.Work) factory.Page {
	counts := map[string]int{"total": len(items)}
	for _, w := range items {
		counts[w.Category]++
	}
	return factory.Page{Items: items, Counts: counts, Total: len(items)}
}

func testModel(t *testing.T, follow int64) (*model, *script) {
	t.Helper()
	s := &script{}
	m := newModel(t.Context(), s, factory.Query{Team: 42}, follow, 5*time.Second)
	t.Cleanup(func() { m.key("ctrl+c", epoch) })
	return m, s
}

// Deliver a resource's in-flight response without depending on the order in
// which goroutines or wall-clock timers happen to run in a test.
func reply(m *model, k resource, p factory.Page, w factory.Work, err error, now time.Time) {
	if m.reads[k].cancel == nil {
		m.start(k)
	}
	m.apply(result{resource: k, ticket: m.reads[k].ticket, page: p, work: w, err: err}, now)
}
func sendPage(m *model, now time.Time, items ...factory.Work) {
	reply(m, board, page(items...), factory.Work{}, nil, now)
}

func TestEscAfterAttentionJumpRestoresSelection(t *testing.T) {
	m, _ := testModel(t, 0)
	a, b := row(81, "active"), row(29, "active")
	sendPage(m, epoch, b, a)
	m.key("down", epoch)
	m.key("enter", epoch)
	if s := m.screen(epoch); !s.Panes.open[paneDetails] || s.Detail == nil || s.Detail.ID != a.ID || s.Loading || s.Pinned {
		t.Fatalf("opening should show the selected row, read with the board: %+v", s)
	}
	a.Owner = "Builder"
	b.Category, b.Waiting = "attention", "choose release branch"
	sendPage(m, epoch.Add(time.Second), a, b, row(30, "attention"))
	s := m.screen(epoch.Add(time.Second))
	events := slices.Clone(s.Events)
	changes := strings.Join(events, "\n")
	if s.Selected != a.ID || s.Detail.Owner != "Builder" || !strings.HasPrefix(s.Note, "Attention · #29") || len(events) != 2 || !strings.Contains(changes, b.Waiting) || !strings.Contains(changes, "Builder") {
		t.Fatalf("board change interrupted the pane or was missed: %+v", s)
	}
	m.key("a", epoch)
	if s := m.screen(epoch); s.Selected != b.ID || s.Detail.ID != b.ID || s.Detail.Waiting != b.Waiting || s.Pinned {
		t.Fatalf("jump didn't show the reason immediately: %+v", s)
	}
	sendPage(m, epoch.Add(2*time.Second), b) // A fell off the page, not necessarily finished
	m.key("esc", epoch)
	if s := m.screen(epoch); s.Selected != a.ID || s.Detail.ID != a.ID || s.Detail.Owner != "Builder" || !s.Pinned || !slices.Equal(s.Events, events) {
		t.Fatalf("did not restore A intact: %+v", s)
	}
	m.key("esc", epoch)
	if s := m.screen(epoch); s.Panes.open[paneDetails] || s.Selected != a.ID || s.Detail.ID != a.ID || s.Pinned {
		t.Fatalf("lost selected ID after closing the pane: %+v", s)
	}
	m.key("down", epoch)
	if m.selected.work.ID != b.ID {
		t.Fatal("could not navigate away from an off-page selection")
	}
}

func TestDetailsToggle(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 120, 30
	a, b := row(81, "active"), row(29, "review")
	sendPage(m, epoch, a, b)
	if m.panes.open[paneDetails] {
		t.Fatal("Details start closed")
	}
	m.key("d", epoch)
	if !m.panes.open[paneDetails] {
		t.Fatal("d did not open Details")
	}
	m.key("d", epoch)
	if m.panes.open[paneDetails] || m.reads[item].cancel != nil {
		t.Fatal("d did not close Details")
	}
	m.key("enter", epoch)
	if !m.panes.open[paneDetails] {
		t.Fatal("Enter did not open Details")
	}
	m.key("enter", epoch)
	if m.panes.open[paneDetails] || m.reads[item].cancel != nil {
		t.Fatal("a second Enter did not close Details")
	}
	m.key("enter", epoch)
	m.key("d", epoch)
	if m.panes.open[paneDetails] {
		t.Fatal("d did not close what Enter opened")
	}
	if m.selected.work.ID != a.ID {
		t.Fatal("toggling moved the selection")
	}
}

func TestDetailsFollowsSelection(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 160, 40
	a, b := row(81, "active"), row(29, "review")
	a.Title, b.Title = "First item", "Second item"
	sendPage(m, epoch, a, b)
	m.key("d", epoch)
	if v := m.view(); !strings.Contains(v, "Details · work #81") || !strings.Contains(v, "First item") {
		t.Fatalf("Details does not show the selection:\n%s", v)
	}
	m.key("down", epoch)
	v := m.view()
	if !strings.Contains(v, "Details · work #29") || strings.Contains(v, "Details · work #81") {
		t.Fatalf("Details did not follow ↓:\n%s", v)
	}
	if m.reads[item].cancel != nil {
		t.Fatal("an item on the page needs no read by ID")
	}
}

func TestJumpOffPagePins(t *testing.T) {
	m, s := testModel(t, 0)
	m.width, m.height = 160, 40
	on := row(1, "active")
	sendPage(m, epoch, on)
	off := row(9, "attention")
	off.Title = "Off the page"
	m.attention = sample{off, epoch}
	s.detail = off
	cmd := m.key("a", epoch)
	if cmd == nil {
		t.Fatal("pinning an item starts a read by ID")
	}
	if sc := m.screen(epoch); !sc.Pinned || sc.Selected != 9 {
		t.Fatalf("not pinned: %+v", sc)
	}
	if v := m.view(); !strings.Contains(v, "Details · work #9 · not in this list") {
		t.Fatalf("the pane does not say the item is not in the list:\n%s", v)
	}
	m.key("down", epoch)
	if sc := m.screen(epoch); sc.Pinned || sc.Selected != 1 || m.pinned != nil || m.reads[item].cancel != nil {
		t.Fatalf("↓ did not return to the list's order and clear the pin: %+v", sc)
	}
}

func TestPinnedItemRefreshes(t *testing.T) {
	m, s := testModel(t, 0)
	m.width, m.height = 160, 40
	sendPage(m, epoch, row(1, "active"))
	off := row(9, "active")
	m.attention = sample{off, epoch}
	s.detail = off
	m.apply(m.key("a", epoch)().(result), epoch)
	if len(s.ids) != 1 || s.ids[0] != 9 {
		t.Fatalf("first read: %v", s.ids)
	}
	m.reads[item].due = time.Now().Add(-time.Second) // the next tick finds the read due
	timer := m.schedule(time.Now())
	if timer == nil {
		t.Fatal("no refresh scheduled for the pinned item")
	}
	_, cmd := m.Update(timer())
	if cmd == nil || m.reads[item].cancel == nil {
		t.Fatal("a pinned item is not read again on the next tick")
	}
	cmd()
}

func TestSelectedItemLeavingListKeepsPanes(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 160, 40
	a, b := row(1, "active"), row(2, "active")
	a.Title, b.Title = "First", "Second"
	sendPage(m, epoch, a, b)
	m.key("down", epoch)
	m.key("d", epoch)
	sendPage(m, epoch.Add(time.Second), a) // #2 left the page
	s := m.screen(epoch.Add(time.Second))
	if !s.Panes.open[paneDetails] || s.Selected != 2 || !s.Pinned || s.Detail.ID != 2 {
		t.Fatalf("the pane lost the item that left the list: %+v", s)
	}
	if v := m.view(); !strings.Contains(v, "Details · work #2 · not in this list") {
		t.Fatalf("no 'not in this list':\n%s", v)
	}
	m.key("down", epoch)
	if m.selected.work.ID != 1 || m.pinned != nil {
		t.Fatalf("↓ should select the list's first item, selected %d", m.selected.work.ID)
	}
}

func TestChangesStripYieldsToPanes(t *testing.T) {
	m, _ := testModel(t, 0)
	sendPage(m, epoch, row(1, "active"))
	m.events.Add("Observation gap · board paused; new baseline")
	m.key("d", epoch)
	m.width, m.height = 160, 24
	if v := m.view(); strings.Contains(v, "Observed changes") {
		t.Fatalf("the strip shows at 24 rows with Details open:\n%s", v)
	}
	m.width, m.height = 160, 40
	if v := m.view(); !strings.Contains(v, "Observed changes") {
		t.Fatalf("the strip is missing at 40 rows:\n%s", v)
	}
	m.key("d", epoch)
	m.height = 24
	if v := m.view(); !strings.Contains(v, "Observed changes") {
		t.Fatalf("the strip is missing with no pane open:\n%s", v)
	}
}

func TestCursorHistoryAndFilterInvalidateOldRequests(t *testing.T) {
	m, s := testModel(t, 0)
	s.page = page(row(1, "active"), row(2, "review"))
	s.page.NextCursor = "opaque+/=cursor"
	m.apply(m.begin()().(result), epoch)
	m.key("j", epoch)
	old := m.start(board)().(result)
	oldCtx := s.lastCtx
	next := m.key("]", epoch)
	if oldCtx.Err() != context.Canceled {
		t.Fatal("obsolete board read not canceled")
	}
	s.page = page(row(3, "attention"))
	m.apply(next().(result), epoch)
	m.apply(old, epoch)
	if q := s.queries[len(s.queries)-1]; q.Cursor != "opaque+/=cursor" || q.Team != 42 || q.Category != "all" {
		t.Fatalf("changed cursor or filter: %+v", q)
	}
	if s := m.screen(epoch); s.Selected != 3 || !s.HasPrev || s.HasNext || len(s.Events) != 0 {
		t.Fatalf("late result replaced next page: %+v", s)
	}
	s.page = page(row(2, "attention"), row(1, "active"))
	previous := m.key("[", epoch)
	m.apply(previous().(result), epoch)
	if s := m.screen(epoch); s.Selected != 2 || s.HasPrev || m.query.Cursor != "" || len(s.Events) != 0 {
		t.Fatalf("return lost selection or inferred a transition between pages: %+v", s)
	}
	old = m.start(board)().(result)
	filtered := m.key("c", epoch)
	s.page = page(row(7, "attention"))
	m.apply(filtered().(result), epoch)
	m.apply(old, epoch)
	if s := m.screen(epoch); s.Category != "attention" || s.Selected != 7 || len(s.Events) != 0 || s.HasPrev || m.query.Team != 42 {
		t.Fatalf("obsolete filter result or history: %+v", s)
	}
}

func TestDisconnectedKeepsSnapshotAndReconnectMarksGap(t *testing.T) {
	m, _ := testModel(t, 0)
	a := row(8, "active")
	sendPage(m, epoch, a)
	fail := errors.New("connection refused")
	at := epoch.Add(5 * time.Second)
	reply(m, board, factory.Page{}, factory.Work{}, fail, at)
	s := m.screen(at)
	if s.Total != 1 || s.Selected != 8 || s.Counts["active"] != 1 || !strings.Contains(s.Status, "Disconnected · last read 5s ago") {
		t.Fatalf("error cleared or relabeled last good snapshot: %+v", s)
	}
	if m.reads[board].due.Sub(at) != 10*time.Second {
		t.Fatal("first failure did not back off")
	}
	for range 12 {
		reply(m, board, factory.Page{}, factory.Work{}, fail, at)
	}
	if m.reads[board].due.Sub(at) != time.Minute {
		t.Fatal("retries must have a bounded backoff")
	}
	if m.key("r", at) == nil || m.key("r", at) != nil {
		t.Fatal("manual retry should bypass backoff but not overlap itself")
	}
	a.Category = "attention"
	sendPage(m, at, a)
	s = m.screen(at)
	if s.Detail.Category != "attention" || len(s.Events) != 1 || !strings.Contains(s.Events[0], "Observation gap") || m.attention.work.ID != 0 || !strings.HasPrefix(s.Status, "Live") || m.reads[board].due.Sub(at) != m.interval {
		t.Fatalf("reconnect should rebaseline, not invent a transition: %+v", s)
	}
	sendPage(m, at, a)
	if len(m.events.Entries()) != 1 {
		t.Fatal("stable snapshots should not repeat the gap")
	}
}

func TestFreezeDiscardsInflightResultAndAllowsOneManualRead(t *testing.T) {
	m, s := testModel(t, 0)
	a := row(4, "active")
	sendPage(m, epoch, a)
	s.page = page(row(4, "attention"))
	stale := m.start(board)().(result)
	readCtx := s.lastCtx
	m.key(" ", epoch)
	m.apply(stale, epoch)
	if v := m.screen(epoch); readCtx.Err() != context.Canceled || !v.Frozen || v.Loading || v.Detail.Category != "active" || !m.reads[board].due.IsZero() {
		t.Fatalf("freeze did not hold display: %+v", v)
	}
	once := m.key("r", epoch)
	m.apply(once().(result), epoch.Add(time.Second))
	if v := m.screen(epoch); !v.Frozen || v.Detail.Category != "attention" || !m.reads[board].due.IsZero() || m.attention.work.ID != 0 {
		t.Fatalf("manual read should not restart polling or compare across pause: %+v", v)
	}
	resume := m.key(" ", epoch)
	m.apply(resume().(result), epoch.Add(2*time.Second))
	if v := m.screen(epoch); v.Frozen || m.reads[board].due.IsZero() || len(s.queries) != 3 {
		t.Fatalf("resume did not restore periodic reads: %+v", v)
	}
}

func TestFollowPollsOnlyRequestedIDAndKeepsLastGoodOnFailure(t *testing.T) {
	m, s := testModel(t, 51)
	s.detail = row(51, "active")
	m.apply(m.begin()().(result), epoch)
	m.key("esc", epoch)
	m.key("c", epoch)
	s.detail.Category = "attention"
	m.apply(m.key("r", epoch)().(result), epoch.Add(time.Second))
	if v := m.screen(epoch); !v.Follow || !v.Inspect || v.Selected != 51 || v.Detail.Category != "attention" || len(v.Events) != 1 || len(s.queries) != 0 || len(s.ids) != 2 || s.ids[0] != 51 || s.ids[1] != 51 {
		t.Fatalf("did not follow stable ID: %+v", v)
	}
	reply(m, item, factory.Page{}, factory.Work{}, errors.New("not found"), epoch.Add(5*time.Second))
	if v := m.screen(epoch.Add(6 * time.Second)); v.Detail.ID != 51 || !strings.Contains(v.Status, "last read 5s ago") || !strings.Contains(v.Status, "not found") {
		t.Fatalf("missing detail must not imply completion: %+v", v)
	}
}

func TestWakeStartsOnlyDueResourcesAndQuitCancelsReads(t *testing.T) {
	m, s := testModel(t, 0)
	sendPage(m, epoch, row(4, "active"))
	off := row(7, "active") // an item off the page is read by ID, on its own schedule
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	reply(m, item, factory.Page{}, off, nil, epoch)
	m.reads[item].due = time.Now().Add(time.Hour)
	timer := m.schedule(time.Now())
	if timer == nil {
		t.Fatal("no refresh scheduled")
	}
	_, cmd := m.Update(timer())
	if cmd == nil || !m.reads[item].due.After(time.Now()) || m.reads[item].cancel != nil || m.reads[board].cancel == nil {
		t.Fatal("timer should start overdue board independently of detail")
	}
	// Execute the detail fetch separately, then quit while its result is in transit.
	fetch := m.start(item)
	fetch()
	ctx := s.lastCtx
	_, quit := m.Update(tea.KeyPressMsg{Code: 'c', Mod: tea.ModCtrl})
	if ctx.Err() != context.Canceled || quit == nil {
		t.Fatal("quit left an in-flight read")
	}
	if _, ok := quit().(tea.QuitMsg); !ok {
		t.Fatal("Ctrl-C didn't quit")
	}
}

func TestOffPageDetailDoesNotReplayBoardTransitions(t *testing.T) {
	m, _ := testModel(t, 0)
	a, b := row(15, "active"), row(16, "review")
	sendPage(m, epoch, a, b)
	m.key("enter", epoch)
	a.Category = "attention"
	sendPage(m, epoch.Add(time.Second), a, b)
	sendPage(m, epoch.Add(2*time.Second), b)
	reply(m, item, factory.Page{}, a, nil, epoch.Add(3*time.Second))
	if s := m.screen(epoch); s.Detail.Category != "attention" || len(s.Events) != 1 {
		t.Fatalf("duplicate transition after leaving page: %+v", s)
	}
	a.Category = "finished"
	reply(m, item, factory.Page{}, a, nil, epoch.Add(4*time.Second))
	if s := m.screen(epoch); len(s.Events) != 2 || !strings.Contains(s.Events[0], "attention → finished") {
		t.Fatalf("off-page item no longer monitored: %+v", s)
	}
}

func TestBoardShowsDeferredAndUnknownCategories(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 80, 12
	later, newer := row(1, "deferred"), row(2, "unknown")
	later.Title, newer.Title, newer.RawCategory = "Moved to the next milestone", "Added by a newer controller", "later"
	sendPage(m, epoch, later, newer)
	view := render(m.screen(epoch))
	for _, want := range []string{"1 Deferred", "1 unknown", "Deferred   Moved to the next milestone", "unknown    Added by a newer controller"} {
		if !strings.Contains(view, want) {
			t.Fatalf("missing %q:\n%s", want, view)
		}
	}
	assertGolden(t, "board_deferred", view)
	m.query.Category = "deferred"
	if filtered := render(m.screen(epoch)); !strings.Contains(filtered, "Work · Deferred") {
		t.Fatalf("the category filter does not name Deferred:\n%s", filtered)
	}
	m.query.Category = "all"
	m.key("down", epoch)
	m.key("enter", epoch)
	if detail := render(m.screen(epoch)); !strings.Contains(detail, "unknown") || !strings.Contains(detail, "Category") || !strings.Contains(detail, "later") {
		t.Fatalf("the detail does not keep the raw category:\n%s", detail)
	}
	m.key("esc", epoch)
	m.key("up", epoch)
	m.key("enter", epoch)
	if detail := render(m.screen(epoch)); strings.Contains(detail, "Category") || !strings.Contains(detail, "State       Deferred") {
		t.Fatalf("a known category shows a raw line, or the state is not Deferred:\n%s", detail)
	}
}

// Follow mode (synth watch work ID) shows the details and nothing else. This
// golden was captured before the panes were built, and it must not change.
func TestWatchWorkStaysDetailOnly(t *testing.T) {
	m, s := testModel(t, 91)
	m.width, m.height = 100, 20
	s.detail = factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index", Category: "active", Status: "running", Team: "Core", Repository: "team/project", Session: "bound", PR: 731}
	m.apply(m.begin()().(result), epoch)
	assertGolden(t, "follow_detail", render(m.screen(epoch)))
}

func TestEscFromNeedsYouReturnsToPanel(t *testing.T) {
	m, s := testModel(t, 0)
	m.width, m.height = 160, 40
	sendPage(m, epoch, row(1, "active"))
	m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 5, Title: "Needs a decision"}}}}
	s.detail = row(5, "attention")
	if v := m.view(); !strings.Contains(v, "Needs you") {
		t.Fatalf("the panel is not open:\n%s", v)
	}
	cmd := m.key("enter", epoch)
	if cmd == nil || !m.screen(epoch).Pinned || m.inbox == nil {
		t.Fatal("Enter did not pin the item and keep the panel open underneath")
	}
	if v := m.view(); strings.Contains(v, "Needs a decision") || !strings.Contains(v, "Details · work #5 · not in this list") {
		t.Fatalf("the board does not show the pinned item:\n%s", v)
	}
	m.key("esc", epoch)
	if s := m.screen(epoch); s.Pinned || s.Selected != 1 {
		t.Fatalf("Esc did not clear the pin and restore the selection: %+v", s)
	}
	if v := m.view(); !strings.Contains(v, "Needs a decision") {
		t.Fatalf("Esc did not show Needs you again:\n%s", v)
	}
}

func TestEscFromFindReturnsToResults(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 160, 40
	sendPage(m, epoch, row(1, "active"))
	m.key("/", epoch)
	m.Update(tea.PasteMsg{Content: "37"})
	hit := factory.Work{ID: 91, IssueNumber: 37, GitHubOwner: "A", GitHubRepo: "docs", Title: "Found it"}
	c.searchMatches = []factory.Work{hit}
	m.receiveSearch(m.key("enter", epoch)().(searchResult), epoch)
	cmd := m.key("enter", epoch)
	if cmd == nil || m.pinned == nil || m.pinned.id != 91 || m.search == nil {
		t.Fatal("Enter on a result did not pin it and keep find open underneath")
	}
	if v := m.view(); !strings.Contains(v, "Details · work #91 · not in this list") || strings.Contains(v, "Find GitHub issue") {
		t.Fatalf("the board does not show the result:\n%s", v)
	}
	m.key("esc", epoch)
	if v := m.view(); !strings.Contains(v, "A/docs#37 · work #91") || m.pinned != nil {
		t.Fatalf("Esc did not return to the results:\n%s", v)
	}
}

// A pinned item is read by ID. Until that read gives something, the pane says it
// is reading, and a failed read shows its error: never an empty item, never "Live".
func TestPinnedItemSaysReadingThenShowsAFailedRead(t *testing.T) {
	m, s := testModel(t, 0)
	m.width, m.height = 160, 40
	sendPage(m, epoch, row(1, "active"))
	m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 5, Title: "Needs a decision"}}}}
	if m.key("enter", epoch) == nil || !m.screen(epoch).Pinned {
		t.Fatal("Enter did not pin the item")
	}
	view := m.view()
	if !strings.Contains(view, "Details · work #5 · not in this list") || !strings.Contains(view, "Reading details…") || strings.Contains(view, "observed unknown") {
		t.Fatalf("before the read returns, the pane must say it is reading:\n%s", view)
	}
	reply(m, item, factory.Page{}, factory.Work{}, errors.New("controller said 404"), epoch)
	view = m.view()
	if !strings.Contains(view, "Details unavailable · controller said 404") || strings.Contains(view, "Reading details…") || strings.Contains(view, "observed unknown") {
		t.Fatalf("a failed read is not shown:\n%s", view)
	}
	withColour(t, true) // a failure is in the failed tone
	if got := runFor(t, render(m.screen(epoch)), "Details unavailable · controller said 404"); !strings.Contains(got.sgr, fgOf(stateStyle(meaningFailed))) {
		t.Fatalf("a failed read is not in the failed tone: %q", got.sgr)
	}
	s.detail = row(5, "attention")
	reply(m, item, factory.Page{}, row(5, "attention"), nil, epoch.Add(time.Second))
	view = m.view()
	if strings.Contains(view, "Details unavailable") || strings.Contains(view, "Reading details…") || !strings.Contains(view, "attention") {
		t.Fatalf("a good read does not replace the note:\n%s", view)
	}
}

func TestPinnedItemKeepsItsFactsWhenARefreshFails(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 160, 40
	sendPage(m, epoch, row(1, "active"))
	off := row(9, "attention")
	off.Title = "Off the page"
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	reply(m, item, factory.Page{}, off, nil, epoch.Add(time.Second))
	if v := m.view(); strings.Contains(v, "Detail read failed") || !strings.Contains(v, "Off the page") {
		t.Fatalf("a good read shows a failure or no facts:\n%s", v)
	}
	reply(m, item, factory.Page{}, factory.Work{}, errors.New("offline"), epoch.Add(5*time.Second))
	v := m.view()
	if !strings.Contains(v, "Detail read failed · offline") || !strings.Contains(v, "Off the page") {
		t.Fatalf("a failed refresh hides its error or the last good facts:\n%s", v)
	}
}

// After a jump from Needs you or find, that panel stays open out of sight. n and /
// open a panel of their own: it must be drawn and get the keys, and it replaces the
// hidden one. Esc from it lands on the board, with the jumped item still shown.
func TestPanelKeysAfterAJump(t *testing.T) {
	hit := factory.Work{ID: 91, IssueNumber: 37, GitHubOwner: "A", GitHubRepo: "docs", Title: "Found it"}
	jumps := map[string]func(t *testing.T) (*model, *script){
		"needs you": func(t *testing.T) (*model, *script) {
			m, s := testModel(t, 0)
			m.width, m.height = 160, 40
			sendPage(m, epoch, row(1, "active"))
			m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 5, Title: "Needs a decision"}}}}
			s.detail = row(5, "attention")
			m.key("enter", epoch)
			return m, s
		},
		"find": func(t *testing.T) (*model, *script) {
			m, s := testModel(t, 0)
			m.width, m.height = 160, 40
			sendPage(m, epoch, row(1, "active"))
			m.key("/", epoch)
			m.Update(tea.PasteMsg{Content: "37"})
			s.searchMatches = []factory.Work{hit}
			m.receiveSearch(m.key("enter", epoch)().(searchResult), epoch)
			m.key("enter", epoch)
			return m, s
		},
	}
	for name, jump := range jumps {
		t.Run(name+" then /", func(t *testing.T) {
			m, _ := jump(t)
			if !m.overlayHidden || m.pinned == nil {
				t.Fatal("the jump did not pin the item and hide its panel")
			}
			m.key("/", epoch)
			if m.search == nil || m.inbox != nil || m.overlayHidden {
				t.Fatalf("/ did not open a visible find: search %v, inbox %v, hidden %v", m.search != nil, m.inbox != nil, m.overlayHidden)
			}
			if v := m.view(); !strings.Contains(v, "Find GitHub issue") {
				t.Fatalf("find is not drawn:\n%s", v)
			}
			m.Update(tea.PasteMsg{Content: "2511"})
			if m.search.input != "2511" {
				t.Fatalf("find did not get the keys: %q", m.search.input)
			}
			if cmd := m.key("enter", epoch); cmd == nil {
				t.Fatal("Enter did not run the search")
			}
			m.key("esc", epoch)
			if m.search != nil || m.inbox != nil || m.overlayHidden || m.pinned == nil {
				t.Fatalf("Esc did not land on the board with the item still shown: search %v, inbox %v, pinned %v", m.search != nil, m.inbox != nil, m.pinned != nil)
			}
			if v := m.view(); !strings.Contains(v, "not in this list") {
				t.Fatalf("the board does not show the jumped item:\n%s", v)
			}
		})
		t.Run(name+" then n", func(t *testing.T) {
			m, _ := jump(t)
			if m.key("n", epoch) == nil {
				t.Fatal("n did not start reading Needs you")
			}
			if m.inbox == nil || m.search != nil || m.overlayHidden {
				t.Fatalf("n did not open a visible Needs you: inbox %v, search %v, hidden %v", m.inbox != nil, m.search != nil, m.overlayHidden)
			}
			if v := m.view(); !strings.Contains(v, "Needs you") || strings.Contains(v, "Details · work") {
				t.Fatalf("Needs you is not drawn:\n%s", v)
			}
			m.key("esc", epoch)
			if m.inbox != nil || m.overlayHidden || m.pinned == nil {
				t.Fatal("Esc did not land on the board with the item still shown")
			}
		})
	}
}
